"""Conversion over time, against the post-onboarding paywall that was live. Read-only.

Answers "was each paywall's conversion spread evenly across the time it ran, or did a few good
days carry it?" Three panels sharing one time axis, every one shaded by the paywall era:

  1. Sign-ups per day — the denominator. A rate over a handful of sign-ups is noise.
  2. Every subscriber as a dot at their SIGN-UP time (the paywall they saw), filled if they ever
     paid (a 28+ day grant), hollow if it was a trial that never converted, with a ring if it is
     still running. Bunching is visible here directly.
  3. Rolling conversion: subscribed within 72h of sign-up, over the sign-ups in a trailing window,
     with a 95% Wilson band; each era's overall rate is drawn as a flat segment so a window can be
     compared with its era. Windows with fewer than `--min-n` sign-ups are not plotted.

WHICH PAYWALL A USER SAW: their `firstAppVersion` when recorded (exact — a user who signed up on
an old build saw the old paywall), else the era live at their sign-up time from the release tags.
The era table, version mapping and the per-era summary printed at the end are the same numbers
the iOS Developer menu's "Paywall History" screen shows; update both together.

EXCLUSIONS and sandbox handling are `report_conversion_by_release.py`'s.

    python scripts/plot_conversion_by_paywall.py                 # production → plots/*.pdf
    python scripts/plot_conversion_by_paywall.py --window 14 --png
"""

import argparse
import math
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.plot_user_lift_timelines import (  # noqa: E402
    DEFAULT_NAME_EXCLUSIONS,
    OUTPUT_DIR,
    REGION,
    parse_dt,
    scan_users,
)
from scripts.report_conversion_by_release import EXCLUSIONS, PAID_MIN_DAYS, scan, wilson  # noqa: E402

WINDOW_72H = timedelta(hours=72)

# Paywall designs. Colours are the reference categorical order, one per DESIGN, so the two runs
# of the carousel (and of the first-week page) share a colour.
DESIGNS = {
    "original": ("Original carousel (X to close)", "#2a78d6"),
    "none": ("No post-onboarding paywall", "#a8a7a2"),
    "carousel": ("Redesigned carousel — Smart Sessions first", "#eb6834"),
    "firstweek": ("First-week page — timeline + guarantee", "#1baf7a"),
    "intro": ("Intro offer — \\$59.99 vs \\$89.99, 72h countdown", "#6250d6"),
    "bodymap": ("Body map — 3D muscle map", "#e87ba4"),
}

# (start UTC, design, label). Starts are the first production sign-up on that build where
# `firstAppVersion` shows it, else the release tag (submission) date.
ERAS = [
    (datetime(2026, 4, 15, 23, 45), "original", "1.0.0–1.0.5"),
    (datetime(2026, 7, 27, 22, 53), "none", "1.0.9–1.1.1"),
    (datetime(2026, 8, 27, 21, 43), "carousel", "1.1.3–1.1.4"),
    (datetime(2026, 10, 1, 16, 16), "firstweek", "1.1.5"),
    (datetime(2026, 10, 13, 10, 33), "carousel", "1.1.6"),
    (datetime(2026, 10, 23, 22, 19), "firstweek", "1.1.7"),
    (datetime(2026, 11, 19, 23, 53), "intro", "1.1.8"),
    (datetime(2026, 12, 10, 0, 7), "bodymap", "1.2.0"),
]
VERSION_ERA = {"1.1.3": 2, "1.1.4": 2, "1.1.5": 3, "1.1.6": 4, "1.1.7": 5, "1.1.8": 6, "1.2.0": 7}

# Things that changed WITHOUT changing the paywall, drawn as dashed markers because they can move
# conversion on their own. v1.1.4 was never tagged; its date is the commit's.
EVENTS = [
    (datetime(2026, 9, 7, 14, 16), "v1.1.4: Google Ads conversion\ntracking fixed (paywall unchanged)"),
]

INK = "#0b0b0b"
INK2 = "#52514e"
GRID = "#e4e3df"


def era_index(created, first_version):
    if first_version in VERSION_ERA:
        return VERSION_ERA[first_version]
    idx = None
    for i, (start, _, _) in enumerate(ERAS):
        if created >= start:
            idx = i
    return idx


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", default="production")
    ap.add_argument("--window", type=int, default=14, help="Rolling window in days (default 14).")
    ap.add_argument("--min-n", type=int, default=15, help="Hide windows with fewer sign-ups.")
    ap.add_argument("--since", default="2026-08-01", help="Plot start date (default 2026-08-01).")
    ap.add_argument("--png", action="store_true", help="Also write a PNG beside the PDF.")
    args = ap.parse_args()

    db = boto3.resource("dynamodb", region_name=REGION)
    users = [u for u in scan_users(db, args.env, EXCLUSIONS, DEFAULT_NAME_EXCLUSIONS) if u["created"]]
    props = {p["userId"]: p for p in scan(db, args.env, "user-properties")}
    grants = defaultdict(list)
    for g in scan(db, args.env, "entitlement-grants"):
        if g.get("transactionEnvironment") != "Sandbox":
            grants[g["userId"]].append(g)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    rows = []
    for u in users:
        era = era_index(u["created"], props.get(u["userId"], {}).get("firstAppVersion"))
        if era is None:
            continue  # before launch
        gs = grants.get(u["userId"], [])
        row = {"created": u["created"], "era": era, "sub72": False, "paid": False, "active": False,
               "sub": bool(gs)}
        if gs:
            first = min(parse_dt(g["startUtc"]) for g in gs)
            row["sub72"] = first - u["created"] <= WINDOW_72H
            spans = [(parse_dt(g["startUtc"]), parse_dt(g["endUtc"])) for g in gs if g.get("endUtc")]
            row["paid"] = any((e - s).days >= PAID_MIN_DAYS for s, e in spans)
            row["active"] = any(e > now for _, e in spans)
        rows.append(row)

    # ---- per-era summary (what the iOS screen shows)
    print(f"\n{args.env}: {len(rows)} sign-ups since launch, assigned to the paywall they saw.\n")
    print(f"  {'era':12} {'design':10} {'from':10} {'to':10} {'signups':>7} {'sub<72h':>16} {'paid ever':>16}")
    summary = []
    for i, (start, design, label) in enumerate(ERAS):
        end = ERAS[i + 1][0] if i + 1 < len(ERAS) else now
        rs = [r for r in rows if r["era"] == i]
        n, k, p = len(rs), sum(r["sub72"] for r in rs), sum(r["paid"] for r in rs)
        young = sum(1 for r in rs if now - r["created"] < WINDOW_72H)
        lo, hi = wilson(k, n)
        summary.append((i, n, k))
        print(f"  {label:12} {design:10} {start:%Y-%m-%d} {end:%Y-%m-%d} {n:7} "
              f"{k:4} {100 * k / n if n else 0:5.1f}% [{100 * lo:4.1f}–{100 * hi:4.1f}] "
              f"{p:4} {100 * p / n if n else 0:5.1f}%" + (f"   ({young} inside 72h)" if young else ""))

    # ---- figure
    since = datetime.fromisoformat(args.since)
    days = [since + timedelta(days=d) for d in range((now - since).days + 1)]
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "font.family": "sans-serif"})
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(16, 9.5), sharex=True,
                                        gridspec_kw={"height_ratios": [1.1, 0.9, 1.6], "hspace": 0.12})
    fig.patch.set_facecolor("#fcfcfb")

    for ax in (ax1, ax2, ax3):
        ax.set_facecolor("#fcfcfb")
        for i, (start, design, _) in enumerate(ERAS):
            end = ERAS[i + 1][0] if i + 1 < len(ERAS) else now
            if end < since:
                continue
            ax.axvspan(max(start, since), end, color=DESIGNS[design][1], alpha=0.10, lw=0)
            ax.axvline(max(start, since), color=DESIGNS[design][1], lw=1, alpha=0.6)
        ax.grid(axis="y", color=GRID, lw=0.6)
        ax.spines[["top", "right"]].set_visible(False)

    # Era labels along the top.
    for i, (start, design, label) in enumerate(ERAS):
        end = ERAS[i + 1][0] if i + 1 < len(ERAS) else now
        if end < since:
            continue
        mid = max(start, since) + (end - max(start, since)) / 2
        ax1.annotate(label, (mid, 1.0), xycoords=("data", "axes fraction"), xytext=(0, 4),
                     textcoords="offset points", ha="center", va="bottom", fontsize=8.5, color=INK)

    # 1. sign-ups per day
    per_day = defaultdict(int)
    for r in rows:
        per_day[r["created"].date()] += 1
    ax1.bar([d for d in days], [per_day.get(d.date(), 0) for d in days], width=0.8,
            color="#8f8e89", align="edge")
    ax1.set_ylabel("Sign-ups / day")

    # 2. subscribers as dots at sign-up time, stacked within a day
    stack = defaultdict(int)
    for r in sorted((r for r in rows if r["sub"] and r["created"] >= since), key=lambda r: r["created"]):
        d = r["created"].date()
        stack[d] += 1
        x = datetime(d.year, d.month, d.day, 12)
        color = DESIGNS[ERAS[r["era"]][1]][1]
        face = color if r["paid"] else "#fcfcfb"
        ax2.scatter([x], [stack[d]], s=42, facecolors=face, edgecolors=color, linewidths=1.6, zorder=3)
        if r["active"]:
            ax2.scatter([x], [stack[d]], s=110, facecolors="none", edgecolors=INK2, linewidths=0.8, zorder=2)
    ax2.set_ylabel("Subscribers\n(by sign-up day)")
    ax2.set_ylim(0, max(stack.values() or [1]) + 1)
    ax2.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(integer=True))

    # 3. rolling conversion
    win = timedelta(days=args.window)
    xs, ys, los, his = [], [], [], []
    for d in days:
        end = d + timedelta(days=1)
        era = next((i for i in range(len(ERAS) - 1, -1, -1) if d >= ERAS[i][0]), None)
        # Only this era's sign-ups: a trailing window that straddles a switch would blend two paywalls.
        rs = [r for r in rows if r["era"] == era and end - win <= r["created"] < end
              and now - r["created"] >= WINDOW_72H]
        if len(rs) < args.min_n:
            xs.append(d); ys.append(math.nan); los.append(math.nan); his.append(math.nan)
            continue
        k = sum(r["sub72"] for r in rs)
        lo, hi = wilson(k, len(rs))
        xs.append(d); ys.append(100 * k / len(rs)); los.append(100 * lo); his.append(100 * hi)
    ax3.fill_between(xs, los, his, color=INK, alpha=0.08, lw=0)
    ax3.plot(xs, ys, color=INK, lw=2)
    for i, n, k in summary:
        start = ERAS[i][0]
        end = ERAS[i + 1][0] if i + 1 < len(ERAS) else now
        if end < since or not n:
            continue
        ax3.hlines(100 * k / n, max(start, since), end, colors=DESIGNS[ERAS[i][1]][1], lw=3, alpha=0.9)
        ax3.annotate(f"{100 * k / n:.1f}%  ({k}/{n})", (max(start, since) + (end - max(start, since)) / 2,
                     100 * k / n), xytext=(0, 5), textcoords="offset points", ha="center", fontsize=8,
                     color=INK)
    ax3.set_ylabel(f"Subscribed within 72h, %\n(trailing {args.window} days, same era only, 95% band)")
    for when, text in EVENTS:
        if when >= since:
            for ax in (ax1, ax2, ax3):
                ax.axvline(when, color=INK2, lw=1, ls=(0, (3, 3)))
            ax1.annotate(text, (when, 0.97), xycoords=("data", "axes fraction"), xytext=(-4, 0),
                         textcoords="offset points", ha="right", va="top", fontsize=7.5, color=INK2)
    ax3.set_ylim(bottom=0)
    ax3.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO))
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    ax3.set_xlim(since, now)

    handles = [Patch(color=c, alpha=0.5, label=name) for name, c in DESIGNS.values()]
    handles += [
        plt.Line2D([], [], marker="o", ls="", markerfacecolor=INK2, markeredgecolor=INK2, label="Paid (28+ day grant)"),
        plt.Line2D([], [], marker="o", ls="", markerfacecolor="#fcfcfb", markeredgecolor=INK2,
                   label="Trial, never paid"),
        plt.Line2D([], [], marker="o", ls="", markerfacecolor="none", markeredgecolor=INK2, markersize=11,
                   label="Ring: still subscribed"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False, fontsize=8.5,
               bbox_to_anchor=(0.5, 0.0))
    fig.suptitle("Conversion by post-onboarding paywall", x=0.06, ha="left", fontsize=13, color=INK,
                 fontweight="bold")
    fig.text(0.06, 0.935, f"{args.env} · {len(rows)} sign-ups · subscribers placed at their sign-up time · "
             f"generated {now:%Y-%m-%d %H:%M} UTC", fontsize=8.5, color=INK2)
    fig.subplots_adjust(left=0.06, right=0.99, top=0.89, bottom=0.12)

    OUTPUT_DIR.mkdir(exist_ok=True)
    out = OUTPUT_DIR / f"conversion_by_paywall_{args.env}_{now:%Y%m%d}.pdf"
    fig.savefig(out)
    print(f"\nwrote {out}")
    if args.png:
        fig.savefig(out.with_suffix(".png"), dpi=130)
        print(f"wrote {out.with_suffix('.png')}")


if __name__ == "__main__":
    main()
