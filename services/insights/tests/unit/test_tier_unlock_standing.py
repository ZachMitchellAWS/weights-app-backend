"""Relative standing for the tier-unlock insight: ties kept, position breaks them."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lambda"))

from utils import data_curator as dc  # noqa: E402


def _tiers(e1rms: dict[str, float], bw: float = 200, sex: str = "male") -> dict:
    out = {}
    for name in dc.CORE_EXERCISES:
        idx = dc._get_tier_index(name, e1rms[name], bw, sex)
        out[name] = {"tier": dc._get_tier_name(idx), "tier_idx": idx,
                     "position": dc._position_in_tier(name, e1rms[name], bw, sex, idx)}
    return out


def test_ties_are_kept_and_broken_by_position():
    """The staging account that prompted this: three lifts Advanced, two Intermediate."""
    tiers = _tiers({"Deadlifts": 329.9, "Squats": 380.0, "Bench Press": 285.0,
                    "Barbell Rows": 244.1, "Overhead Press": 206.9})
    s = dc._relative_standing(tiers)
    assert s["strongest"] == ["Squats", "Barbell Rows", "Overhead Press"]
    assert s["bottleneck"] == ["Deadlifts", "Bench Press"]
    assert s["all_same_tier"] is False
    assert s["furthest_ahead"] == "Overhead Press"
    assert s["furthest_behind"] == "Deadlifts"
    assert dc._position_label(tiers["Overhead Press"]["position"]) == "high in tier"
    assert dc._position_label(tiers["Squats"]["position"]) == "low in tier"


def test_all_same_tier():
    tiers = _tiers({"Deadlifts": 310, "Squats": 260, "Bench Press": 210,
                    "Barbell Rows": 160, "Overhead Press": 120})
    s = dc._relative_standing(tiers)
    assert s["all_same_tier"] is True
    assert len(s["strongest"]) == 5


def test_top_tier_has_no_position():
    assert dc._position_in_tier("Deadlifts", 800, 200, "male", 5) is None
    assert dc._position_label(None) == "top tier"
