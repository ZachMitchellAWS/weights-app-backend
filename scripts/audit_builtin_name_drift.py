#!/usr/bin/env python3
"""Measure how far users' STORED built-in exercise names/icons have drifted from the
app's current `Exercise.builtInTemplates`.

READ ONLY. Scans the exercises table and compares each non-custom row's stored `name`
and `icon` against the template for the same reserved id.

Why it matters: the backend's insights and sessions services identify the five strength-tier
lifts by NAME (`CORE_EXERCISES`), not by id. A row still carrying a pre-rename name is
invisible to them. The client, meanwhile, overwrites its local template value with whatever
the backend returns, so the stale name also wins on the phone.
"""
import argparse, re, sys
from collections import Counter, defaultdict
from pathlib import Path

import boto3
sys.path.insert(0, str(Path(__file__).resolve().parent))
from plot_user_lift_timelines import REGION, table_name  # noqa: E402

SWIFT = (Path(__file__).resolve().parent.parent.parent
         / "WeightApp/WeightApp/Models/SwiftData/Exercise.swift")


def templates():
    """id-constant -> (name, icon), plus constant -> uuid, parsed from the Swift source."""
    src = SWIFT.read_text()
    ids = dict(re.findall(r'static let (\w+)\s*=\s*UUID\(uuidString:\s*"([^"]+)"\)!', src))
    block = re.search(r'static let builtInTemplates[^=]*= \[(.*?)\n    \]', src, re.S).group(1)
    out = {}
    for line in block.splitlines():
        m = re.match(r'\s*\((\w+),\s*"([^"]+)",\s*\.(\w+),\s*\.(\w+),\s*"([^"]+)"\)', line)
        if m and m.group(1) in ids:
            out[ids[m.group(1)].lower()] = (m.group(2), m.group(5))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="production")
    args = ap.parse_args()

    tmpl = templates()
    print(f"parsed {len(tmpl)} built-in templates from {SWIFT.name}\n")

    ddb = boto3.resource("dynamodb", region_name=REGION)
    table = ddb.Table(table_name(args.env, "exercises"))

    rows, kw = 0, {}
    name_drift = Counter()       # (template_name, stored_name) -> row count
    icon_drift = Counter()
    users_affected = defaultdict(set)
    users_seen = set()
    while True:
        page = table.scan(**kw)
        for it in page.get("Items", []):
            rows += 1
            users_seen.add(it.get("userId"))
            if it.get("deleted"):
                continue
            eid = str(it.get("exerciseItemId", "")).lower()
            t = tmpl.get(eid)
            if not t:
                continue
            want_name, want_icon = t
            got_name, got_icon = it.get("name"), it.get("icon")
            if got_name != want_name:
                name_drift[(want_name, got_name)] += 1
                users_affected[want_name].add(it.get("userId"))
            if got_icon != want_icon:
                icon_drift[(want_icon, got_icon)] += 1
        if "LastEvaluatedKey" not in page:
            break
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    print(f"scanned {rows} exercise rows across {len(users_seen)} users\n")

    CORE = ["Deadlifts", "Squats", "Bench Press", "Barbell Rows", "Overhead Press"]
    print("=== NAME drift (template name <- stored name) ===")
    if not name_drift:
        print("  none")
    for (want, got), n in name_drift.most_common():
        flag = "  <-- TIER LIFT: invisible to insights/sessions" if want in CORE else ""
        print(f"  {want!r:28} stored as {got!r:28} {n:5} rows, "
              f"{len(users_affected[want])} users{flag}")

    print("\n=== ICON drift (template icon <- stored icon) ===")
    if not icon_drift:
        print("  none")
    for (want, got), n in icon_drift.most_common():
        print(f"  {want!r:28} stored as {got!r:28} {n:5} rows")


if __name__ == "__main__":
    main()
