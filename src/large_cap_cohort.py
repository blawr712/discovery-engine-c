"""Freeze a monthly large-cap cohort as a forward test.

The mid and large-cap backtest (DECISIONS.md, 2026-11-04) found no score
that separates large caps in both windows, and both windows have now been
seen. So the large-cap question can only be answered forward. Each month
this module scores every tradeable U.S. company above $10B with the code the
backtest used, on the freeze date alone, and freezes the result.

The ranking score is ``improvement-v1`` (``src.size_study``): it held the
most of each month's biggest winners in the backtest, which is the stated
goal, although it did not pass. Score v3, scored within the band, is frozen
beside it for comparison. The rule that judges the record is fixed in
DECISIONS.md (2026-11-04, "Large-cap forward test").

Baselines are immutable once written. Resolution is the shared resolver's
job (``src.baseline_resolution``, kind ``large_cap``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

import pandas as pd

from src.config import BENCHMARKS
from src.liquidity import MINIMUM_AVERAGE_DOLLAR_VOLUME
from src.research_baseline import DEFAULT_CONFIG as RESEARCH_DEFAULTS
from src.size_study import IMPROVEMENT_INPUTS, IMPROVEMENT_VERSION, improvement_score


VERSION = "large-cap-v1"
KIND = "large_cap"
PREFIX = "large_cap_forward_baseline"
BAND = "large"
# Rows the live run filtered for size above this provider market cap are
# priced. It is only a margin to avoid pricing every mid cap: the band itself
# (above $10B) is checked at the freeze date, as in the backtest.
MINIMUM_PROVIDER_MARKET_CAP = 5_000_000_000
TOP_N = 25
QUANTILES = 5
PRIMARY_SCORE = "score_improvement"
COMPARED_SCORES = ["score_improvement", "score_v3"]
TOP_LABEL = f"improvement_top_{TOP_N}"
SELECTED_CLASSIFICATIONS = (TOP_LABEL, "improvement_quintile_5")
CONTROL_CLASSIFICATIONS = ("improvement_quintile_1",)
HORIZON_DAYS = dict(RESEARCH_DEFAULTS["horizon_days"])
# Prices for the freeze must be current, and two years covers every signal.
PRICE_PERIOD = "2y"
PRICE_TTL_HOURS = 12

# Frozen per name: the inputs, so the score can be rebuilt, and the two
# signals that were strongest in the large-cap scan, for later reading.
FROZEN_SIGNALS = (
    *IMPROVEMENT_INPUTS,
    "pit_operating_margin_ttm",
    "pit_share_change_1y",
    "pit_earnings_yield",
)

INTERPRETATION_WARNING = (
    "A forward test of a score that did not pass its backtest. The top 25 is "
    "a list to research, not a recommendation, and SPY is the bar it has to "
    "beat."
)


def candidate_rows(results: list[dict]) -> list[dict]:
    """Saved-run rows the live screen dropped for being too big to score."""
    rows = []
    for row in results:
        if str(row.get("status")) != "FILTERED":
            continue
        if not str(row.get("reason_flags") or "").startswith("Above maximum market cap"):
            continue
        cap = _number(row.get("market_cap"))
        if cap is not None and cap >= MINIMUM_PROVIDER_MARKET_CAP:
            rows.append(row)
    return rows


def definition() -> dict:
    return {
        "version": VERSION,
        "band": "market cap above $10B at the freeze date",
        "ranking_score": PRIMARY_SCORE,
        "ranking_definition": IMPROVEMENT_VERSION,
        "ranking_inputs": list(IMPROVEMENT_INPUTS),
        "compared_scores": list(COMPARED_SCORES),
        "top_n": TOP_N,
        "minimum_average_dollar_volume": MINIMUM_AVERAGE_DOLLAR_VOLUME,
        "scored_with": "src.backtest.build_backtest with as_of, size_band large",
    }


def build_large_cap_baseline(
    frame: pd.DataFrame,
    results: list[dict],
    run_id: str,
    baseline_as_of: str,
    *,
    frozen_at: str | None = None,
    market_context: dict | None = None,
    coverage: dict | None = None,
) -> dict:
    """Rank one date's in-band observations and freeze them into cohorts."""
    anchor = _parse_time(baseline_as_of)
    frame = frame.copy()
    if frame.empty:
        raise ValueError("No large caps were inside the band at the freeze date.")
    frame[PRIMARY_SCORE] = improvement_score(frame)
    names = {
        str(row.get("ticker") or "").upper(): row for row in results
    }
    frame["_order"] = -frame[PRIMARY_SCORE].fillna(-math.inf)
    frame = frame.sort_values(["_order", "ticker"]).drop(columns="_order")
    scored = frame[frame[PRIMARY_SCORE].notna()]
    v3_rank = (
        frame["score_v3"].rank(ascending=False, method="first")
        if "score_v3" in frame else pd.Series(index=frame.index, dtype=float)
    )

    candidates = []
    total = len(scored)
    for index, (position, row) in enumerate(frame.iterrows()):
        ticker = str(row["ticker"])
        if pd.isna(row[PRIMARY_SCORE]):
            classification, rank = "unscored", None
        elif index < TOP_N:
            classification, rank = TOP_LABEL, index + 1
        else:
            bucket = min(QUANTILES - 1, index * QUANTILES // total)
            classification, rank = f"improvement_quintile_{QUANTILES - bucket}", index + 1
        source = names.get(ticker, {})
        candidate = {
            "ticker": ticker,
            "company_name": source.get("company_name"),
            "country": row.get("country"),
            "sector": row.get("sector"),
            "industry": source.get("industry"),
            "classification": classification,
            "improvement_rank": rank,
            PRIMARY_SCORE: _number(row.get(PRIMARY_SCORE)),
            "score_v3": _number(row.get("score_v3")),
            "score_v3_confidence": _number(row.get("score_v3_confidence")),
            "score_v3_excluded": bool(row.get("score_v3_excluded")),
            "v3_rank_in_band": (
                int(v3_rank[position]) if pd.notna(v3_rank.get(position)) else None
            ),
            "universe_market_cap": _number(row.get("universe_market_cap")),
            "universe_cap_basis": row.get("universe_cap_basis"),
            "average_dollar_volume_30d": _number(row.get("average_dollar_volume_30d")),
            **{name: _number(row.get(name)) for name in FROZEN_SIGNALS},
            "signal_date": row.get("date"),
            "benchmark": BENCHMARKS.get(str(row.get("country") or ""), "SPY"),
            "baseline_as_of": baseline_as_of,
            "tracking_status": "pending",
            "horizons": {
                label: {
                    "eligible_at": (anchor + timedelta(days=days)).isoformat(),
                    "status": "pending",
                }
                for label, days in sorted(HORIZON_DAYS.items())
            },
        }
        candidates.append(candidate)

    baseline = {
        "schema_version": 1,
        "kind": KIND,
        "run_id": run_id,
        "model_version": VERSION,
        "baseline_as_of": baseline_as_of,
        "frozen_at": frozen_at or datetime.now(timezone.utc).isoformat(),
        "signal_date": str(frame["date"].iloc[0]),
        "candidate_count": len(candidates),
        "cohort_counts": _counts(candidates),
        "selected_classifications": list(SELECTED_CLASSIFICATIONS),
        "control_classifications": list(CONTROL_CLASSIFICATIONS),
        "compared_scores": list(COMPARED_SCORES),
        "config": {"horizon_days": dict(HORIZON_DAYS), "top_n": TOP_N, "quantiles": QUANTILES},
        "definition": definition(),
        "coverage": coverage,
        "market_context": market_context,
        "interpretation_warning": INTERPRETATION_WARNING,
        "official_scores_and_ranks_unchanged": True,
        "candidates": candidates,
    }
    baseline["baseline_id"] = _baseline_id(baseline)
    return baseline


def top_names(baseline: dict) -> list[dict]:
    return [row for row in baseline["candidates"] if row["classification"] == TOP_LABEL]


def render_markdown(baseline: dict) -> str:
    """The frozen top 25, with the inputs behind each score."""
    coverage = baseline.get("coverage") or {}
    lines = [
        f"# Large-cap cohort ({VERSION}) — run {baseline['run_id']}",
        "",
        f"Scored on {baseline['signal_date']}, frozen {baseline['frozen_at'][:10]}. "
        f"{baseline['candidate_count']} tradeable companies above $10B. "
        f"Ranked by `{IMPROVEMENT_VERSION}`: equal-weight percentiles of revenue "
        "growth, revenue acceleration, gross-margin change and 12-month momentum.",
        "",
        f"> {INTERPRETATION_WARNING}",
        "",
    ]
    if coverage:
        lines += [
            "Coverage: " + ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in coverage.items()),
            "",
        ]
    lines += [
        "| # | Ticker | Company | Sector | Market cap $B | Score | Rev growth % | Rev accel pts | GM change pts | 12M momentum % | v3 rank |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in top_names(baseline):
        cap = row.get("universe_market_cap")
        lines.append(
            f"| {row['improvement_rank']} | {row['ticker']} | {row.get('company_name') or ''} | "
            f"{row.get('sector') or ''} | {_fmt(cap / 1e9 if cap else None, 0)} | "
            f"{_fmt(row.get(PRIMARY_SCORE), 1)} | "
            f"{_fmt(_pct(row.get('pit_revenue_growth_ttm')), 1)} | "
            f"{_fmt(_pct(row.get('pit_revenue_acceleration')), 1)} | "
            f"{_fmt(_pct(row.get('pit_gross_margin_change')), 1)} | "
            f"{_fmt(_pct(row.get('v2_momentum_long')), 1)} | "
            f"{row.get('v3_rank_in_band') or '—'} |"
        )
    lines += [
        "",
        "Cohorts: " + ", ".join(f"{name} {count}" for name, count in baseline["cohort_counts"].items()),
        "",
        "Measured at 1M, 3M, 6M and 1Y against SPY by `--resolve-baselines RUN_ID "
        "--baseline large_cap`; the rule that judges the record is in DECISIONS.md.",
        "",
    ]
    return "\n".join(lines)


def export_large_cap_baseline(baseline: dict, output_directory: Path) -> dict[str, str]:
    """Write the cohort as JSON, CSV and Markdown. Never overwrite."""
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    stem = f"{PREFIX}_{baseline['run_id']}_{baseline['model_version']}"
    json_path = output_directory / f"{stem}.json"
    csv_path = output_directory / f"{stem}.csv"
    markdown_path = output_directory / f"large_cap_cohort_{baseline['run_id']}.md"
    if json_path.exists():
        raise FileExistsError(
            f"A large-cap cohort already exists for this run: {json_path.name}. "
            "Cohorts are immutable; delete it deliberately if it must be rebuilt."
        )
    _atomic_text(json_path, json.dumps(baseline, indent=2, sort_keys=True, default=str))
    rows = [
        {key: value for key, value in candidate.items() if key != "horizons"}
        | {
            f"eligible_{label}": horizon["eligible_at"]
            for label, horizon in sorted(candidate["horizons"].items())
        }
        for candidate in baseline["candidates"]
    ]
    _atomic_text(csv_path, pd.DataFrame(rows).to_csv(index=False))
    _atomic_text(markdown_path, render_markdown(baseline))
    return {
        "large_cap_baseline_json_path": str(json_path),
        "large_cap_baseline_csv_path": str(csv_path),
        "large_cap_cohort_markdown_path": str(markdown_path),
    }


def existing_baseline(output_directory: Path, run_id: str) -> Path | None:
    matches = sorted(Path(output_directory).glob(f"{PREFIX}_{run_id}_*.json"))
    return matches[-1] if matches else None


def _counts(candidates: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for candidate in candidates:
        counts[candidate["classification"]] = counts.get(candidate["classification"], 0) + 1
    return dict(sorted(counts.items()))


def _baseline_id(baseline: dict) -> str:
    payload = json.dumps(
        [
            [row["ticker"], row["classification"], row["improvement_rank"]]
            for row in baseline["candidates"]
        ] + [baseline["baseline_as_of"], baseline["model_version"]],
        sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_time(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _pct(value: object) -> float | None:
    number = _number(value)
    return None if number is None else number * 100.0


def _fmt(value: object, digits: int) -> str:
    number = _number(value)
    return "—" if number is None else f"{number:.{digits}f}"


def _atomic_text(path: Path, text: str) -> None:
    descriptor, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=path.suffix, dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
