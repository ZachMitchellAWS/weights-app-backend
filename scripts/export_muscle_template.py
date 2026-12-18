#!/usr/bin/env python3
"""Export an empty muscle-involvement template, ready to hand to a model.

The app ships `WeightApp/WeightApp/Resources/muscle_involvement.json` -- which muscles each
exercise trains, and how hard. Writing 137 entries by hand is not realistic, so the intended
workflow is: export this template, have a model populate it, have a second model check it, drop
it back into the app, and then LOOK at it on the figure using the Muscle Involvement studio in
the developer menu.

Two decisions this file encodes, both worth knowing before editing it:

  * THE EXERCISE LIST IS READ OUT OF THE SWIFT SOURCE, never retyped. `Exercise.builtInTemplates`
    is the only place the 137 are defined, so parsing it is what stops this template drifting
    from the app. Same read-only parse `icon-studio/seed_current.py` uses.

  * THE MUSCLE LIST IS READ OUT OF THE INSTALLED PACKAGE, never retyped either -- straight from
    `BullMuscleMap`'s `groups.json`. A model drop that changes the regions therefore changes this
    template automatically; map v3 took it from 34 to 37 with no edit here.

  * THE OUTPUT IS SELF-DESCRIBING. The `_readme` block carries the legal muscle ids, the band for
    each category, and what the categories mean -- so the file can be pasted into a model with no
    other context and still be populated correctly. A template that needs a separate prompt to
    explain it will eventually be used without one.

READ-ONLY with respect to the app: it never writes into WeightApp/, only to the repo root.

    python scripts/export_muscle_template.py
    python scripts/export_muscle_template.py --keep-existing   # carry current mappings over
"""

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
EXERCISE_SWIFT = REPO / "WeightApp" / "WeightApp" / "Models" / "SwiftData" / "Exercise.swift"
GROUPS_JSON = (REPO / "WeightApp" / "Packages" / "BullMuscleMap" / "Sources"
               / "BullMuscleMap" / "Resources" / "groups.json")
LIVE_DATA = REPO / "WeightApp" / "WeightApp" / "Resources" / "muscle_involvement.json"
DEFAULT_OUT = REPO / "muscle_involvement.template.json"

EXPECTED_EXERCISES = 137
CATEGORIES = ("primary", "secondary", "tertiary", "stabilizer")
BANDS = {
    "primary": [0.80, 1.00],
    "secondary": [0.55, 0.79],
    "tertiary": [0.30, 0.54],
    "stabilizer": [0.01, 0.29],
}
MEANING = {
    "primary": "the muscle the exercise is for",
    "secondary": "meaningfully trained, but not the target",
    "tertiary": "contributes",
    "stabilizer": "holds position, does not move the load",
}

ID_RE = re.compile(r'static let (\w+Id)\s*=\s*UUID\(uuidString: "([0-9a-fA-F-]+)"\)!')
ROW_RE = re.compile(
    r'\(\s*(?P<var>\w+Id)\s*,\s*"(?P<name>[^"]+)"\s*,'
    r'\s*\.(?P<load>\w+)\s*,\s*\.(?P<move>\w+)\s*,\s*"(?P<icon>[^"]+)"\s*\)'
)


def read_exercises():
    """(uuid, name, movementType) for all 132, in builtInTemplates order."""
    if not EXERCISE_SWIFT.is_file():
        sys.exit(f"cannot find the iOS model at {EXERCISE_SWIFT}")
    text = EXERCISE_SWIFT.read_text(encoding="utf-8")

    ids = dict(ID_RE.findall(text))
    start = text.find("static let builtInTemplates")
    if start < 0:
        sys.exit("`static let builtInTemplates` is gone from Exercise.swift -- adapt this parser")
    end = text.find("\n    ]", start)

    rows = []
    for match in ROW_RE.finditer(text[start:end]):
        var = match.group("var")
        if var not in ids:
            sys.exit(f"{var} appears in builtInTemplates but has no id constant")
        rows.append((ids[var], match.group("name"), match.group("move")))

    if len(rows) != EXPECTED_EXERCISES:
        sys.exit(
            f"parsed {len(rows)} exercises, expected {EXPECTED_EXERCISES}. Either the list "
            "changed (update EXPECTED_EXERCISES) or the literal's formatting moved and ROW_RE "
            "no longer matches every line."
        )
    return rows


def read_muscles():
    if not GROUPS_JSON.is_file():
        sys.exit(f"cannot find the muscle list at {GROUPS_JSON}")
    return [region["id"] for region in json.loads(GROUPS_JSON.read_text(encoding="utf-8"))]


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--keep-existing", action="store_true",
        help="carry over mappings already in the shipped file, so only the empty ones need work"
    )
    args = parser.parse_args()

    exercises = read_exercises()
    muscles = read_muscles()

    existing = {}
    if args.keep_existing and LIVE_DATA.is_file():
        existing = json.loads(LIVE_DATA.read_text(encoding="utf-8")).get("exercises", {})

    out = {}
    carried = 0
    for uuid, name, movement in exercises:
        prior = existing.get(uuid, {})
        entry = {"name": name, "movement": movement}
        has_any = False
        for category in CATEGORIES:
            values = prior.get(category) or {}
            entry[category] = dict(values)
            has_any = has_any or bool(values)
        carried += has_any
        out[uuid] = entry

    document = {
        "_readme": {
            "task": "For each exercise, list the muscles it trains under the right category, "
                    "each with a value inside that category's band.",
            "keys": "Exercise UUIDs. Do not change them, do not add or remove exercises. "
                    "'name' and 'movement' are context for you and are ignored by the app.",
            "values": "0-1 and PERCEPTUAL -- 0.5 should LOOK half as lit, not emit half the "
                      "light. The app converts to linear space before rendering.",
            "bands": BANDS,
            "meaning": MEANING,
            "muscles": muscles,
            "rules": [
                "Use only muscle ids from the 'muscles' list -- spelling must match exactly.",
                "A muscle may appear in at most ONE category per exercise.",
                "A value must fall inside its own category's band; the app rejects the file "
                "at launch otherwise.",
                "Within a category, vary the values. Two tertiary muscles are rarely involved "
                "to exactly the same degree, and being able to say so is the point of having "
                "a number as well as a category.",
                "Leave a category empty rather than inventing an entry for it.",
                "Prefer fewer, more honest entries over exhaustive ones -- everything listed "
                "lights up on a 3D figure, and a body lit everywhere says nothing.",
            ],
        },
        "exercises": out,
    }

    args.out.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    empty = len(out) - carried
    print(f"wrote {args.out}")
    print(f"  {len(out)} exercises, {len(muscles)} legal muscle ids")
    if args.keep_existing:
        print(f"  carried over {carried} existing mapping(s); {empty} still empty")
    else:
        print(f"  all {empty} empty -- pass --keep-existing to carry the current ones over")


if __name__ == "__main__":
    main()
