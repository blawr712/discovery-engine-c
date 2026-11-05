"""One scorecard for every forward test, pooled across monthly cohorts.

Each forward test in DECISIONS.md was given its rule before any cohort was
frozen: which cohorts count, the primary horizon (6M), how the cohorts are
pooled (mean with Newey-West standard errors, 5 lags), and what pass and
retirement mean. A single resolution reports one cohort; this module reads
every resolution and frozen baseline under the exports directory, picks the
cohorts each rule counts, and applies the rule.

It decides nothing early. Until 12 counted cohorts have resolved at 6M, a
test's readings are provisional and its status is ``watching``. Cohorts the
rules do not count (the Oct 19 large-cap backfill, a second cohort in the
same month, a large-cap cohort frozen late) are listed and kept out of the
pooled numbers.

Every per-cohort figure comes from the resolver (``src.baseline_resolution``
and ``src.ai_review_resolution``) except the v3 and large-cap tests', which
need groups the resolver does not report and are computed here from the resolved
names. This module only reads files.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import tempfile

from src.baseline_resolution import _spearman
from src.model_tests import NEWEY_WEST_LAGS, newey_west_t


VERSION = "scorecard-1"
HORIZONS = ("1M", "3M", "6M", "1Y")
PRIMARY_HORIZON = "6M"
FIRST_MONTH = "2026-11"
REQUIRED_COHORTS = 12
WINS_NEEDED = 7
T_NEEDED = 2.0
WINNER_SHARE_NEEDED = 10.0
LARGE_CAP_TOP_N = 25
LARGE_CAP_MAX_FREEZE_LAG_DAYS = 7
# The v3 under test. A different version starts a fresh record.
V3_VERSION = "v3.2-shadow-composite"
V3_RANKED = ("passes", "low_v3_quintile")
V3_REJECTED = ("low_v3_quintile", "rejected_by_filters")
MINIMUM_IC_NAMES = 50
MINIMUM_GROUP_NAMES = 5

BASELINE_PREFIXES = {
    "moonshot": "moonshot_forward_baseline",
    "research": "research_forward_baseline",
    "large_cap": "large_cap_forward_baseline",
}
RUN_ID_IN_NAME = re.compile(r"(\d{8}T\d{6}Z-[0-9a-f]{8})")


# --- Reading ---------------------------------------------------------------

def load_cohorts(output_directory: Path) -> list[dict]:
    """Every frozen baseline, with its latest resolution when one exists."""
    output_directory = Path(output_directory)
    cohorts = []
    for kind, prefix in sorted(BASELINE_PREFIXES.items()):
        for path in sorted(output_directory.glob(f"{prefix}_*.json")):
            match = RUN_ID_IN_NAME.search(path.name)
            baseline = _read_json(path)
            if not match or not baseline or not baseline.get("candidates"):
                continue
            run_id = match.group(1)
            resolution = _resolution(output_directory, kind, run_id)
            if resolution and resolution.get("baseline_id") not in (None, baseline.get("baseline_id")):
                resolution = None
            cohorts.append(cohort_record(kind, baseline, resolution))
    return sorted(cohorts, key=lambda cohort: (cohort["kind"], cohort["baseline_as_of"]))


def cohort_record(kind: str, baseline: dict, resolution: dict | None) -> dict:
    """The parts of a baseline and its resolution the scorecard uses."""
    anchor = str(baseline["baseline_as_of"])
    horizons = baseline["candidates"][0].get("horizons") or {}
    return {
        "kind": kind,
        "run_id": baseline.get("run_id"),
        "baseline_id": baseline.get("baseline_id"),
        "model_version": baseline.get("model_version"),
        "baseline_as_of": anchor,
        "frozen_at": baseline.get("frozen_at") or anchor,
        "month": anchor[:7],
        "eligible_at": {
            label: str(horizon.get("eligible_at"))
            for label, horizon in horizons.items() if horizon.get("eligible_at")
        },
        "resolution": resolution,
    }


def _resolution(output_directory: Path, kind: str, run_id: str) -> dict | None:
    names = [f"baseline_resolution_{kind}_{run_id}.json"]
    if kind == "moonshot":
        # Resolutions written before kinds existed were named without one.
        names.append(f"baseline_resolution_{run_id}.json")
    for name in names:
        resolved = _read_json(output_directory / name)
        if resolved is not None:
            return resolved
    return None


def _read_json(path: Path) -> dict | None:
    try:
        with Path(path).open("r", encoding="utf-8") as file:
            value = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _resolved(cohort: dict, label: str) -> bool:
    resolution = cohort.get("resolution") or {}
    return label in (resolution.get("eligible_horizons") or []) and label in (
        resolution.get("horizons") or {}
    )


# --- Per-cohort observations -------------------------------------------------

def defensive_observation(cohort: dict, label: str) -> dict | None:
    """Inside the screen: defensive-v1 against v3, from the resolver."""
    measured = ((cohort["resolution"] or {}).get("horizons") or {}).get(label, {}).get(
        "screen_comparison"
    )
    if not measured:
        return None
    coefficients = measured.get("information_coefficient") or {}
    return {
        "names": measured.get("resolved"),
        "defensive_ic": coefficients.get("score_defensive"),
        "v3_ic": coefficients.get("score_v3"),
        "defensive_minus_v3_ic": measured.get("defensive_minus_v3_information_coefficient"),
        "most_minus_least_defensive_median": measured.get("most_minus_least_defensive_median_percent"),
    }


def bank_lane_observation(cohort: dict, label: str) -> dict | None:
    """The bank lane against the dearer half and against the v3 lane."""
    measured = ((cohort["resolution"] or {}).get("horizons") or {}).get(label, {}).get(
        "bank_lane_comparison"
    )
    if not measured:
        return None
    lane = measured.get("passes_bank_lane") or {}
    dearer = measured.get("bank_dearer_half") or {}
    return {
        "names": (lane.get("resolved") or 0) + (dearer.get("resolved") or 0),
        "lane_median": lane.get("median_excess_percent"),
        "cheaper_minus_dearer_median": measured.get("cheaper_minus_dearer_median_percent"),
        "lane_minus_v3_lane_median": measured.get("bank_lane_minus_v3_lane_median_percent"),
    }


def ai_review_observation(cohort: dict, label: str) -> dict | None:
    """Clear and caution together against avoid, from the frozen reviews.

    A cohort whose reviews are a dry run is not an AI-review cohort at all.
    One with real reviews but no ``avoid`` names (or no others) still counts
    as a cohort; it just adds no spread.
    """
    comparison = (cohort["resolution"] or {}).get("ai_review_comparison")
    if not comparison or comparison.get("dry_run"):
        return None
    measured = (comparison.get("horizons") or {}).get(label)
    if not measured:
        return None
    verdicts = measured.get("by_verdict") or {}
    count = lambda name: (verdicts.get(name) or {}).get("resolved") or 0  # noqa: E731
    return {
        "names": measured.get("resolved"),
        "avoid": count("avoid"),
        "clear_and_caution": count("clear") + count("caution"),
        "rest_minus_avoid_median": measured.get("rest_minus_avoid_median_percent"),
        "checklist_version": comparison.get("checklist_version"),
    }


def large_cap_observation(cohort: dict, label: str) -> dict | None:
    """The top 25 against SPY, the band's rank correlation, and winner share.

    Winner share is the share of the top 25's resolved names whose excess
    return is in the top 10% of the whole band's resolved names. The v3
    comparison takes the 25 highest v3 scores within the band.
    """
    resolution = cohort["resolution"] or {}
    report = (resolution.get("horizons") or {}).get(label)
    if not report:
        return None
    rows = []
    for candidate in resolution.get("candidates") or []:
        horizon = (candidate.get("horizons") or {}).get(label) or {}
        if horizon.get("status") != "resolved" or "excess_return_percent" not in horizon:
            continue
        rows.append((candidate, float(horizon["excess_return_percent"]), horizon))
    if not rows:
        return None
    ordered = sorted((excess for _, excess, _ in rows), reverse=True)
    cut = ordered[max(1, len(ordered) // 10) - 1]
    benchmark = [
        float(horizon["benchmark_return_percent"]) for _, _, horizon in rows
        if isinstance(horizon.get("benchmark_return_percent"), (int, float))
    ]
    top_label = f"improvement_top_{LARGE_CAP_TOP_N}"
    top = [row for row in rows if row[0].get("classification") == top_label]
    top_frozen = sum(
        1 for candidate in resolution.get("candidates") or []
        if candidate.get("classification") == top_label
    )
    v3_ranked = sorted(
        (candidate for candidate in resolution.get("candidates") or []
         if isinstance((candidate.get("scores") or {}).get("score_v3"), (int, float))),
        key=lambda candidate: (-candidate["scores"]["score_v3"], str(candidate.get("ticker"))),
    )[:LARGE_CAP_TOP_N]
    v3_tickers = {str(candidate.get("ticker")) for candidate in v3_ranked}
    v3_top = [row for row in rows if str(row[0].get("ticker")) in v3_tickers]
    comparison = report.get("model_comparison") or {}

    def basket(group: list) -> dict:
        values = [excess for _, excess, _ in group]
        return {
            "resolved": len(values),
            "mean_excess": round(statistics.fmean(values), 2) if values else None,
            "median_excess": round(statistics.median(values), 2) if values else None,
            "winner_share": (
                round(100.0 * sum(1 for value in values if value >= cut) / len(values), 2)
                if values else None
            ),
        }

    top_basket, v3_basket = basket(top), basket(v3_top)
    return {
        "names": len(rows),
        "spy_return": round(statistics.median(benchmark), 2) if benchmark else None,
        "top_25_mean_excess": top_basket["mean_excess"],
        "top_25_median_excess": top_basket["median_excess"],
        "top_25_winner_share": top_basket["winner_share"],
        "top_25_resolved": top_basket["resolved"],
        "top_25_unresolved": top_frozen - top_basket["resolved"],
        "band_ic": (comparison.get("score_improvement") or {}).get("information_coefficient"),
        "v3_band_ic": (comparison.get("score_v3") or {}).get("information_coefficient"),
        "v3_top_25_mean_excess": v3_basket["mean_excess"],
        "v3_top_25_winner_share": v3_basket["winner_share"],
    }


def v3_observation(cohort: dict, label: str) -> dict | None:
    """Score v3 as a screen, and its frozen challenger on the same names.

    The rank correlation is over the names v3 ranked (``passes`` and
    ``low_v3_quintile``). Passing names are the v3 lane; rejected names are
    the low quintiles and the names its filters exclude. Banks, funds,
    illiquid, duplicate and unscored names are in neither group. Cohorts
    frozen before screen statuses existed fall back to every name with a v3
    score, for reading only; no such cohort is counted.
    """
    resolution = cohort["resolution"] or {}
    if label not in (resolution.get("horizons") or {}):
        return None
    candidates = resolution.get("candidates") or []
    rows = []
    for candidate in candidates:
        horizon = (candidate.get("horizons") or {}).get(label) or {}
        if horizon.get("status") == "resolved" and "excess_return_percent" in horizon:
            rows.append((candidate, float(horizon["excess_return_percent"]), horizon))
    if not rows:
        return None
    with_status = any(candidate.get("screen_status") for candidate in candidates)

    def score(candidate, name):
        value = (candidate.get("scores") or {}).get(name)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    ranked = [
        row for row in rows
        if score(row[0], "score_v3") is not None
        and (not with_status or row[0].get("screen_status") in V3_RANKED)
    ]
    v3_ic = (
        _spearman([score(c, "score_v3") for c, _, _ in ranked], [e for _, e, _ in ranked])
        if len(ranked) >= MINIMUM_IC_NAMES else None
    )
    both = [row for row in ranked if score(row[0], "score_v3_challenger") is not None]
    common_v3 = common_challenger = None
    if len(both) >= MINIMUM_IC_NAMES:
        outcomes = [e for _, e, _ in both]
        common_v3 = _spearman([score(c, "score_v3") for c, _, _ in both], outcomes)
        common_challenger = _spearman([score(c, "score_v3_challenger") for c, _, _ in both], outcomes)
    passing = [e for c, e, _ in rows if c.get("screen_status") == "passes"]
    rejected = [e for c, e, _ in rows if c.get("screen_status") in V3_REJECTED]
    enough = len(passing) >= MINIMUM_GROUP_NAMES and len(rejected) >= MINIMUM_GROUP_NAMES
    passing_median = round(statistics.median(passing), 2) if enough else None
    rejected_median = round(statistics.median(rejected), 2) if enough else None
    spy = [
        float(horizon["benchmark_return_percent"]) for candidate, _, horizon in rows
        if candidate.get("benchmark") == "SPY"
        and isinstance(horizon.get("benchmark_return_percent"), (int, float))
    ]
    return {
        "names": len(ranked),
        "v3_ic": v3_ic,
        "passes_median": passing_median,
        "rejected_median": rejected_median,
        "passes_minus_rejected_median": (
            round(passing_median - rejected_median, 2) if enough else None
        ),
        # Cohorts frozen before screen statuses have no groups to count.
        "passes": len(passing) if with_status else None,
        "rejected": len(rejected) if with_status else None,
        "challenger_ic": common_challenger,
        "v3_ic_same_names": common_v3,
        "challenger_minus_v3_ic": (
            round(common_challenger - common_v3, 4)
            if common_v3 is not None and common_challenger is not None else None
        ),
        "spy_return": round(statistics.median(spy), 2) if spy else None,
    }


def moonshot_observation(cohort: dict, label: str) -> dict | None:
    """Moonshot's selected cohorts against its controls."""
    report = ((cohort["resolution"] or {}).get("horizons") or {}).get(label)
    if not report:
        return None
    difference = report.get("selected_minus_control") or {}
    return {
        "names": (report.get("selected") or {}).get("resolved", 0)
        + (report.get("control") or {}).get("resolved", 0),
        "selected_minus_control_median": difference.get("median_excess_percent"),
        "selected_minus_control_win_rate": difference.get("win_rate_percent"),
        "comparable": report.get("comparable"),
    }


# --- The tests -------------------------------------------------------------

def _v3_screen_rule(pooled: dict) -> tuple[list[dict], str | None]:
    ic, spread = pooled["v3_ic"], pooled["passes_minus_rejected_median"]
    criteria = [
        _criterion("Mean rank correlation over the names v3 ranked above 0 with Newey-West t of at least 2",
                   _mean_and_t(ic), _positive_and_significant(ic)),
        _criterion(f"Passing names beat rejected names on median excess in at least {WINS_NEEDED} of {REQUIRED_COHORTS}",
                   _wins(spread), _enough_wins(spread)),
    ]
    retire = _above(0, ic["mean"])
    return criteria, "retire or rework v3: mean rank correlation is negative" if retire else None


def _v3_challenger_rule(pooled: dict) -> tuple[list[dict], str | None]:
    difference = pooled["challenger_minus_v3_ic"]
    criteria = [
        _criterion("v3.0's rank correlation beats v3.2's on the same names on average, with t of at least 2",
                   _mean_and_t(difference), _positive_and_significant(difference)),
    ]
    return criteria, None


def _defensive_rule(pooled: dict) -> tuple[list[dict], str | None]:
    ic, diff, spread = pooled["defensive_ic"], pooled["defensive_minus_v3_ic"], pooled[
        "most_minus_least_defensive_median"]
    criteria = [
        _criterion("Mean within-screen IC above 0 with Newey-West t of at least 2",
                   _mean_and_t(ic), _positive_and_significant(ic)),
        _criterion("Beats v3's own within-screen IC on average",
                   _signed(diff["mean"], 4), _above(diff["mean"], 0)),
        _criterion(f"Most defensive third beats the least defensive on median in at least {WINS_NEEDED} of {REQUIRED_COHORTS}",
                   _wins(spread), _enough_wins(spread)),
    ]
    retire = _above(0, ic["mean"])
    return criteria, "retire: mean IC is negative" if retire else None


def _bank_rule(pooled: dict) -> tuple[list[dict], str | None]:
    spread, versus = pooled["cheaper_minus_dearer_median"], pooled["lane_minus_v3_lane_median"]
    criteria = [
        _criterion("Cheaper half beats the dearer half on median excess on average",
                   _signed(spread["mean"], 2, " pts"), _above(spread["mean"], 0)),
        _criterion(f"... and in at least {WINS_NEEDED} of {REQUIRED_COHORTS} cohorts",
                   _wins(spread), _enough_wins(spread)),
        _criterion("Lane median not below the v3 lane's on average",
                   _signed(versus["mean"], 2, " pts"),
                   None if versus["mean"] is None else versus["mean"] >= 0),
    ]
    # The bank lane is kept or retired; there is no third outcome.
    return criteria, "retire: banks return to not_scored_by_v3"


def _ai_review_rule(pooled: dict) -> tuple[list[dict], str | None]:
    spread = pooled["rest_minus_avoid_median"]
    criteria = [
        _criterion("Pooled spread (clear and caution minus avoid) above 0 with t of at least 2",
                   _mean_and_t(spread, " pts"), _positive_and_significant(spread)),
        _criterion(f"The other names beat avoid in at least {WINS_NEEDED} of {REQUIRED_COHORTS} cohorts",
                   _wins(spread), _enough_wins(spread)),
        _criterion("Holds within the v3 lane on its own",
                   "only v3-lane names are reviewed",
                   True if spread["observations"] else None),
    ]
    retire = _above(0, spread["mean"])
    return criteria, "retire: the pooled spread is negative" if retire else None


def _large_cap_rule(pooled: dict) -> tuple[list[dict], str | None]:
    excess, ic, share = pooled["top_25_mean_excess"], pooled["band_ic"], pooled["top_25_winner_share"]
    criteria = [
        _criterion("Top 25's equal-weight return beats SPY on average",
                   _signed(excess["mean"], 2, " pts"), _above(excess["mean"], 0)),
        _criterion(f"... and in at least {WINS_NEEDED} of {REQUIRED_COHORTS} cohorts",
                   _wins(excess), _enough_wins(excess)),
        _criterion("Mean band rank correlation above 0 with Newey-West t of at least 2",
                   _mean_and_t(ic), _positive_and_significant(ic)),
        _criterion(f"Top 25's winner share above {WINNER_SHARE_NEEDED:.0f}% on average",
                   _plain(share["mean"], 1, "%"), _above(share["mean"], WINNER_SHARE_NEEDED)),
    ]
    reasons = []
    if _above(0, ic["mean"]):
        reasons.append("the mean rank correlation is negative")
    if _above(0, excess["mean"]):
        reasons.append("the top 25 trails SPY on average")
    return criteria, ("retire: " + " and ".join(reasons)) if reasons else None


TESTS = (
    {
        "name": "v3_screen",
        "title": "Score v3 as the screen (v3.2)",
        "rule": "DECISIONS.md, 2026-11-05",
        "kind": "research",
        "model_version": V3_VERSION,
        "observe": v3_observation,
        "measures": (
            "v3_ic", "passes_minus_rejected_median", "passes_median", "rejected_median", "spy_return",
        ),
        "market_split": "v3_ic",
        "judge": _v3_screen_rule,
        "pass": "keep v3 as the screen",
        "neither": "inconclusive: v3 stays the screen, flagged unproven",
    },
    {
        "name": "v3_challenger",
        "title": "v3.0 challenger against v3.2",
        "rule": "DECISIONS.md, 2026-11-05",
        "kind": "research",
        "model_version": V3_VERSION,
        "observe": v3_observation,
        "measures": ("challenger_minus_v3_ic", "challenger_ic", "v3_ic_same_names"),
        "judge": _v3_challenger_rule,
        "pass": "replace v3.2 with v3.0",
        "neither": "v3.2 stays",
    },
    {
        "name": "defensive",
        "title": "Defensive ordering inside the screen (defensive-v1)",
        "rule": "DECISIONS.md, 2026-10-26",
        "kind": "research",
        "observe": defensive_observation,
        "measures": ("defensive_ic", "v3_ic", "defensive_minus_v3_ic", "most_minus_least_defensive_median"),
        "judge": _defensive_rule,
        "pass": "adopt defensive-v1 as the screen's sort",
        "neither": "inconclusive: not adopted, not retired",
    },
    {
        "name": "bank_lane",
        "title": "Bank lane",
        "rule": "DECISIONS.md, 2026-10-27",
        "kind": "research",
        "observe": bank_lane_observation,
        "measures": ("cheaper_minus_dearer_median", "lane_minus_v3_lane_median", "lane_median"),
        "judge": _bank_rule,
        "pass": "keep the bank lane",
    },
    {
        "name": "ai_review",
        "title": "AI review veto (review-v1)",
        "rule": "DECISIONS.md, 2026-10-28",
        "kind": "research",
        "observe": ai_review_observation,
        "measures": ("rest_minus_avoid_median", "avoid", "clear_and_caution"),
        "judge": _ai_review_rule,
        "pass": "adopt avoid as a veto in the screen",
        "neither": "inconclusive: not adopted, not retired",
    },
    {
        "name": "large_cap",
        "title": "Large-cap top 25 (large-cap-v1)",
        "rule": "DECISIONS.md, 2026-11-04",
        "kind": "large_cap",
        "last_month": "2027-10",
        "max_freeze_lag_days": LARGE_CAP_MAX_FREEZE_LAG_DAYS,
        "observe": large_cap_observation,
        "measures": (
            "top_25_mean_excess", "top_25_median_excess", "top_25_winner_share", "band_ic",
            "spy_return", "v3_top_25_mean_excess", "v3_top_25_winner_share", "v3_band_ic",
        ),
        "judge": _large_cap_rule,
        "pass": "pass: keep watching large-cap-v1 as a candidate list",
        "neither": "inconclusive: neither passed nor retired",
    },
)

REPORTED = (
    {
        "name": "moonshot",
        "title": "Moonshot selected against control",
        "note": "Reported only.",
        "kind": "moonshot",
        "observe": moonshot_observation,
        "measures": ("selected_minus_control_median", "selected_minus_control_win_rate"),
    },
)


# --- Building --------------------------------------------------------------

def counted_cohorts(cohorts: list[dict], test: dict) -> tuple[list[dict], list[dict]]:
    """The cohorts a test's rule counts, and the others with the reason."""
    last_month = test.get("last_month")
    max_lag = test.get("max_freeze_lag_days")
    version = test.get("model_version")
    counted, excluded, months = [], [], set()
    for cohort in sorted(
        (c for c in cohorts if c["kind"] == test["kind"]), key=lambda c: c["baseline_as_of"],
    ):
        reason = None
        if cohort["month"] < FIRST_MONTH:
            reason = "frozen before the test started"
        elif last_month and cohort["month"] > last_month:
            reason = "after the counted window"
        elif version and cohort["model_version"] != version:
            reason = f"scored by {cohort['model_version']}, not {version}"
        elif max_lag is not None and _days_between(cohort["baseline_as_of"], cohort["frozen_at"]) > max_lag:
            reason = f"frozen more than {max_lag} days after its run"
        elif cohort["month"] in months:
            reason = "a second cohort in the same month"
        elif len(counted) >= REQUIRED_COHORTS:
            reason = f"after the first {REQUIRED_COHORTS} cohorts"
        if reason:
            excluded.append({**cohort, "excluded_because": reason})
            continue
        months.add(cohort["month"])
        counted.append(cohort)
    return counted, excluded


def pool(values: list, label: str) -> dict:
    """Mean, Newey-West t and the count of positive cohorts."""
    present = [float(value) for value in values if isinstance(value, (int, float)) and math.isfinite(value)]
    t = newey_west_t(present, NEWEY_WEST_LAGS[label]) if present else float("nan")
    return {
        "observations": len(present),
        "mean": round(statistics.fmean(present), 4) if present else None,
        "newey_west_t": round(t, 2) if math.isfinite(t) else None,
        "positive": sum(1 for value in present if value > 0),
    }


def build_scorecard(cohorts: list[dict], now: datetime | None = None) -> dict:
    """Apply every pre-registered rule to the cohorts frozen so far."""
    now = now or datetime.now(timezone.utc)
    tests = [_judged_test(cohorts, test) for test in TESTS]
    reported = [_reported_test(cohorts, item) for item in REPORTED]
    return {
        "version": VERSION,
        "generated_at": now.isoformat(),
        "primary_horizon": PRIMARY_HORIZON,
        "required_cohorts": REQUIRED_COHORTS,
        "tests": tests,
        "reported": reported,
    }


def _judged_test(cohorts: list[dict], test: dict) -> dict:
    counted, excluded = counted_cohorts(cohorts, test)
    horizons = {label: _horizon_block(counted, test, label) for label in HORIZONS}
    primary = horizons[PRIMARY_HORIZON]
    criteria, retire_reason = test["judge"](primary["pooled"])
    resolved = primary["cohorts_resolved"]
    if resolved < REQUIRED_COHORTS:
        status = "watching"
        verdict = None
    elif all(item["met"] for item in criteria):
        status, verdict = "decided", test["pass"]
    elif retire_reason:
        status, verdict = "decided", retire_reason
    else:
        status, verdict = "decided", test.get("neither", retire_reason)
    return {
        "name": test["name"],
        "title": test["title"],
        "rule": test["rule"],
        "status": status,
        "verdict": verdict,
        "cohorts_counted": len(counted),
        "counted_runs": [cohort["run_id"] for cohort in counted],
        "cohorts_resolved_at_primary": resolved,
        "decision_due": _decision_due(counted),
        "next_result": _next_result(counted),
        "criteria": criteria,
        "provisional": status == "watching",
        "horizons": horizons,
        "not_counted": [_not_counted(cohort, test) for cohort in excluded],
    }


def _reported_test(cohorts: list[dict], item: dict) -> dict:
    chosen = [c for c in sorted(cohorts, key=lambda c: c["baseline_as_of"]) if c["kind"] == item["kind"]]
    return {
        "name": item["name"],
        "title": item["title"],
        "note": item["note"],
        "cohorts": len(chosen),
        "horizons": {label: _horizon_block(chosen, item, label) for label in HORIZONS},
    }


def _horizon_block(cohorts: list[dict], test: dict, label: str) -> dict:
    rows = []
    for cohort in cohorts:
        if not _resolved(cohort, label):
            continue
        observation = test["observe"](cohort, label)
        rows.append({
            "run_id": cohort["run_id"],
            "month": cohort["month"],
            "anchor": cohort["baseline_as_of"][:10],
            "observation": observation,
            "note": None if observation else "no data for this test in the resolution",
        })
    pooled = {
        measure: pool([(row["observation"] or {}).get(measure) for row in rows], label)
        for measure in test["measures"]
    }
    block = {"cohorts_resolved": len(rows), "cohorts": rows, "pooled": pooled}
    measure = test.get("market_split")
    if measure:
        # Reported only: does the result depend on which way the market went?
        def side(rose: bool) -> dict:
            values = [
                (row["observation"] or {}).get(measure) for row in rows
                if isinstance((row["observation"] or {}).get("spy_return"), (int, float))
                and ((row["observation"]["spy_return"] > 0) == rose)
            ]
            return pool(values, label)

        block["market_split"] = {"measure": measure, "spy_rose": side(True), "spy_fell": side(False)}
    return block


def _not_counted(cohort: dict, test: dict) -> dict:
    readings = {}
    for label in HORIZONS:
        if _resolved(cohort, label):
            readings[label] = test["observe"](cohort, label)
    return {
        "run_id": cohort["run_id"],
        "month": cohort["month"],
        "anchor": cohort["baseline_as_of"][:10],
        "reason": cohort["excluded_because"],
        "readings": readings,
    }


def _decision_due(counted: list[dict]) -> str | None:
    if len(counted) < REQUIRED_COHORTS:
        return None
    return (counted[REQUIRED_COHORTS - 1]["eligible_at"].get(PRIMARY_HORIZON) or "")[:10] or None


def _next_result(counted: list[dict]) -> dict | None:
    upcoming = [
        (moment[:10], label, cohort["run_id"])
        for cohort in counted
        for label, moment in cohort["eligible_at"].items()
        if not _resolved(cohort, label)
    ]
    if not upcoming:
        return None
    day, label, run_id = min(upcoming)
    return {"date": day, "horizon": label, "run_id": run_id}


# --- Criteria helpers ------------------------------------------------------

def _criterion(text: str, value: str, met: bool | None) -> dict:
    return {"criterion": text, "so_far": value, "met": met}


def _above(value, threshold) -> bool | None:
    if value is None or threshold is None:
        return None
    return value > threshold


def _positive_and_significant(pooled: dict) -> bool | None:
    if pooled["mean"] is None:
        return None
    if pooled["newey_west_t"] is None:
        return False
    return pooled["mean"] > 0 and pooled["newey_west_t"] >= T_NEEDED


def _mean_and_t(pooled: dict, unit: str = "") -> str:
    if pooled["mean"] is None:
        return "no cohort yet"
    t = pooled["newey_west_t"]
    lags = NEWEY_WEST_LAGS[PRIMARY_HORIZON]
    return (f"{_signed(pooled['mean'], 4 if not unit else 2, unit)}, "
            + (f"t {t:.2f}" if t is not None else f"t needs {lags + 3} cohorts")
            + f" ({pooled['observations']} cohorts)")


def _wins(pooled: dict) -> str:
    if not pooled["observations"]:
        return "no cohort yet"
    return f"{pooled['positive']} of {pooled['observations']} so far"


def _enough_wins(pooled: dict) -> bool | None:
    return pooled["positive"] >= WINS_NEEDED if pooled["observations"] else None


def _signed(value, digits: int, unit: str = "") -> str:
    return "no cohort yet" if value is None else f"{value:+.{digits}f}{unit}"


def _plain(value, digits: int, unit: str = "") -> str:
    return "no cohort yet" if value is None else f"{value:.{digits}f}{unit}"


def _days_between(start: str, end: str) -> float:
    return (_parse(end) - _parse(start)).total_seconds() / 86400.0


def _parse(value: str) -> datetime:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# --- Rendering -------------------------------------------------------------

LABELS = {
    "defensive_ic": "Defensive IC",
    "v3_ic": "v3 IC",
    "defensive_minus_v3_ic": "Defensive − v3",
    "most_minus_least_defensive_median": "Most − least defensive (median, pts)",
    "cheaper_minus_dearer_median": "Cheaper − dearer (median, pts)",
    "lane_minus_v3_lane_median": "Lane − v3 lane (median, pts)",
    "lane_median": "Lane median (%)",
    "rest_minus_avoid_median": "Clear+caution − avoid (median, pts)",
    "avoid": "Avoid names",
    "clear_and_caution": "Clear+caution names",
    "top_25_mean_excess": "Top 25 vs SPY (mean, pts)",
    "top_25_median_excess": "Top 25 median vs SPY (pts)",
    "top_25_winner_share": "Top 25 winner share (%)",
    "band_ic": "Band IC",
    "spy_return": "SPY (%)",
    "v3_top_25_mean_excess": "v3 top 25 vs SPY (pts)",
    "v3_top_25_winner_share": "v3 top 25 winner share (%)",
    "v3_band_ic": "v3 band IC",
    "challenger_ic": "v3.0 IC (same names)",
    "v3_ic_same_names": "v3.2 IC (same names)",
    "challenger_minus_v3_ic": "v3.0 − v3.2 IC",
    "passes_minus_rejected_median": "Passing − rejected (median, pts)",
    "passes_median": "Passing median (%)",
    "rejected_median": "Rejected median (%)",
    "passes": "Passing names",
    "rejected": "Rejected names",
    "selected_minus_control_median": "Selected − control (median, pts)",
    "selected_minus_control_win_rate": "Selected − control (win rate, pts)",
}


def render_markdown(card: dict) -> str:
    lines = [
        "# Forward-test scorecard",
        "",
        f"Generated {card['generated_at'][:10]}. Every rule below was fixed in DECISIONS.md "
        f"before its first cohort froze. Each test is judged at {card['primary_horizon']} once "
        f"{card['required_cohorts']} counted monthly cohorts have resolved; until then every "
        "reading is provisional and decides nothing. Cohorts are pooled as a mean with "
        "Newey-West standard errors (5 lags at 6M), so a t-statistic appears only after 8 cohorts.",
        "",
        "| Test | Counted cohorts | Resolved at 6M | Status | Next result |",
        "|---|---|---|---|---|",
    ]
    for test in card["tests"]:
        upcoming = test["next_result"]
        lines.append(
            f"| {test['title']} | {test['cohorts_counted']} of {card['required_cohorts']} | "
            f"{test['cohorts_resolved_at_primary']} | "
            f"{test['verdict'] if test['verdict'] else test['status']} | "
            + (f"{upcoming['horizon']} on {upcoming['date']}" if upcoming else "first cohort not frozen yet")
            + " |"
        )
    for test in card["tests"]:
        lines += ["", f"## {test['title']}", "", f"Rule: {test['rule']}. " + (
            f"Decision when the 12th counted cohort reaches 6M, on {test['decision_due']}."
            if test["decision_due"] else
            "Decision once 12 counted cohorts have reached 6M (around April 2028)."
        )]
        if test["verdict"]:
            lines += ["", f"**Verdict: {test['verdict']}.**"]
        lines += [
            "",
            "| Criterion at 6M | So far | Met |",
            "|---|---|---|",
        ]
        for item in test["criteria"]:
            met = "–" if item["met"] is None else ("yes" if item["met"] else "no")
            if test["provisional"] and item["met"] is not None:
                met += " (provisional)"
            lines.append(f"| {item['criterion']} | {item['so_far']} | {met} |")
        lines += _cohort_tables(test)
        if test["not_counted"]:
            lines += ["", "Not counted:", ""]
            for cohort in test["not_counted"]:
                readings = "; ".join(
                    f"{label} " + _reading(observation)
                    for label, observation in cohort["readings"].items()
                ) or "no horizon resolved yet"
                lines.append(f"- `{cohort['run_id']}` (anchored {cohort['anchor']}): {cohort['reason']}. {readings}")
    lines += ["", "## Reported without a rule"]
    for item in card["reported"]:
        lines += ["", f"### {item['title']}", "", item["note"]]
        lines += _cohort_tables(item)
    lines.append("")
    return "\n".join(lines)


def _cohort_tables(test: dict) -> list[str]:
    lines = []
    for label in HORIZONS:
        block = test["horizons"][label]
        if not block["cohorts"]:
            continue
        measures = list(block["pooled"])
        lines += [
            "",
            f"{label}{' (primary)' if label == PRIMARY_HORIZON and 'criteria' in test else ''}:",
            "",
            "| Cohort | Names | " + " | ".join(LABELS.get(m, m) for m in measures) + " |",
            "|---|---|" + "---|" * len(measures),
        ]
        for row in block["cohorts"]:
            observation = row["observation"] or {}
            lines.append(
                f"| {row['anchor']} `{row['run_id'][-8:]}` | {observation.get('names', '–')} | "
                + " | ".join(_cell(observation.get(m), m) for m in measures) + " |"
            )
        pooled = block["pooled"]
        lines.append(
            "| **Mean** | | " + " | ".join(
                _cell(pooled[m]["mean"], m)
                + (f" (t {pooled[m]['newey_west_t']:.2f})" if pooled[m]["newey_west_t"] is not None else "")
                for m in measures
            ) + " |"
        )
        split = block.get("market_split")
        if split:
            name = LABELS.get(split["measure"], split["measure"])
            parts = [
                f"{when}: {_cell(split[key]['mean'], split['measure'])} over {split[key]['observations']} cohorts"
                for key, when in (("spy_rose", "SPY rose"), ("spy_fell", "SPY fell"))
            ]
            lines += ["", f"Reported only, mean {name} when " + "; when ".join(parts) + "."]
    return lines


def _reading(observation: dict | None) -> str:
    if not observation:
        return "no data"
    return ", ".join(
        f"{LABELS.get(key, key)} {_cell(value, key)}" for key, value in observation.items()
        if key != "names" and isinstance(value, (int, float)) and not isinstance(value, bool)
    )


RANK_CORRELATIONS = {
    "defensive_ic", "v3_ic", "defensive_minus_v3_ic", "band_ic", "v3_band_ic", "challenger_ic",
    "v3_ic_same_names", "challenger_minus_v3_ic",
}
COUNTS = {"avoid", "clear_and_caution", "passes", "rejected"}


def _cell(value, measure: str = "") -> str:
    if value is None:
        return "–"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        if measure in RANK_CORRELATIONS:
            return f"{value:+.3f}"
        if measure in COUNTS:
            return f"{value:.1f}" if isinstance(value, float) and not float(value).is_integer() else f"{value:.0f}"
        return f"{value:+.2f}" if measure not in ("spy_return",) and "share" not in measure else f"{value:.2f}"
    return str(value)


# --- Writing ---------------------------------------------------------------

def write_scorecard(output_directory: Path, now: datetime | None = None) -> dict:
    """Build the scorecard from the exports directory and write JSON and Markdown."""
    output_directory = Path(output_directory)
    card = build_scorecard(load_cohorts(output_directory), now)
    json_path = output_directory / "forward_scorecard.json"
    markdown_path = output_directory / "forward_scorecard.md"
    _atomic_write(json_path, json.dumps(card, indent=2, sort_keys=False))
    _atomic_write(markdown_path, render_markdown(card))
    return {"card": card, "json_path": str(json_path), "markdown_path": str(markdown_path)}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
