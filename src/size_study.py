"""Mid and large caps: does any score find winners there?

Reads a ``--size-band`` backtest's observations and answers the questions
fixed in DECISIONS.md (2026-11-04) before any result was seen:

- Q1: does ``score_v3``, scored inside the band, separate?
- Q2: does ``improvement-v1`` (revenue growth, revenue acceleration, gross
  margin change and long momentum, equal-weight percentile ranks) separate?
- Q3: which single signals separate, by the same two-window rule?

Because the aim is owning winners, each candidate score also reports winner
capture: the share of names per score quintile whose 1Y excess return is in
the top 10% of that month's band, against a 10% base rate.

Nothing here changes a live score, screen status or the dashboard.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from src.model_tests import SPLIT
from src.screen_research import SIGNALS, _clean, _ic_series, _windows, classify

STUDY_VERSION = "size-study-v1"
PRIMARY_HORIZON = "1Y"
HORIZONS = ("1Y", "6M", "3M")
QUANTILES = 5
TOP_N = 25
WINNER_SHARE = 0.10
IMPROVEMENT_VERSION = "improvement-v1"
IMPROVEMENT_INPUTS = (
    "pit_revenue_growth_ttm",
    "pit_revenue_acceleration",
    "pit_gross_margin_change",
    "v2_momentum_long",
)
CANDIDATES = ("score_v3", IMPROVEMENT_VERSION)


def improvement_score(frame: pd.DataFrame) -> pd.Series:
    """improvement-v1: mean of each input's within-month percentile rank (0-100).

    Every input is higher-is-better. A name missing an input is scored on the
    rest; a name with none is left unscored.
    """
    ranks = pd.DataFrame(index=frame.index)
    for column in IMPROVEMENT_INPUTS:
        if column in frame:
            ranks[column] = frame.groupby("period")[column].rank(pct=True, method="average") * 100
    if ranks.empty:
        return pd.Series(np.nan, index=frame.index)
    return ranks.mean(axis=1, skipna=True)


def prepare(observations: pd.DataFrame) -> pd.DataFrame:
    frame = observations.copy()
    frame["period"] = frame["period"].astype(str)
    frame[IMPROVEMENT_VERSION] = improvement_score(frame)
    return frame


def _period_buckets(group: pd.DataFrame, column: str, horizon: str) -> pd.DataFrame | None:
    excess = f"excess_{horizon}"
    usable = group[[column, excess]].dropna()
    if len(usable) < QUANTILES * 4 or usable[column].nunique() < QUANTILES:
        return None
    ranks = usable[column].rank(method="first")
    usable = usable.assign(
        quintile=np.minimum(QUANTILES - 1, ((ranks - 1) * QUANTILES // len(usable)).astype(int)) + 1,
        winner=usable[excess] >= usable[excess].quantile(1 - WINNER_SHARE),
    )
    return usable


def outcomes(frame: pd.DataFrame, column: str, horizon: str = PRIMARY_HORIZON,
             split: str = SPLIT) -> dict:
    """Per window: quintile medians, win rates and winner shares, and the top 25.

    Excess returns are already in percent. Each statistic is computed per
    month and then averaged across the window's months, so a month with many
    names counts no more than one with few.
    """
    excess = f"excess_{horizon}"
    rows, top_rows = [], []
    for period, group in frame.groupby("period", sort=True):
        usable = _period_buckets(group, column, horizon)
        if usable is None:
            continue
        window = "fit" if period < split else "holdout"
        for quintile, members in usable.groupby("quintile"):
            rows.append({
                "window": window, "quintile": int(quintile),
                "median_excess": float(members[excess].median()),
                "win_rate": float((members[excess] > 0).mean()),
                "winner_share": float(members["winner"].mean()),
            })
        top = usable.nlargest(TOP_N, column)
        top_rows.append({
            "window": window,
            "median_excess": float(top[excess].median()),
            "win_rate": float((top[excess] > 0).mean()),
            "winner_share": float(top["winner"].mean()),
            "mean_excess": float(top[excess].mean()),
        })
    result = {}
    by_quintile = pd.DataFrame(rows)
    by_top = pd.DataFrame(top_rows)
    for window in ("fit", "holdout"):
        part = by_quintile[by_quintile["window"] == window] if len(by_quintile) else by_quintile
        if part.empty:
            result[window] = None
            continue
        means = part.groupby("quintile")[["median_excess", "win_rate", "winner_share"]].mean()
        top = by_top[by_top["window"] == window]
        result[window] = {
            "months": int(part.groupby("quintile").size().max()),
            "median_excess_percent": [round(v, 2) for v in means["median_excess"]],
            "win_rate_percent": [round(v * 100, 1) for v in means["win_rate"]],
            "winner_share_percent": [round(v * 100, 1) for v in means["winner_share"]],
            "top_25": {
                "median_excess_percent": round(float(top["median_excess"].mean()), 2),
                "mean_excess_percent": round(float(top["mean_excess"].mean()), 2),
                "win_rate_percent": round(float(top["win_rate"].mean()) * 100, 1),
                "winner_share_percent": round(float(top["winner_share"].mean()) * 100, 1),
            } if len(top) else None,
        }
    return result


def _significance(frame: pd.DataFrame, column: str, horizon: str, split: str) -> dict:
    series, coverage = _ic_series(frame, column, horizon)
    windows = _windows(series, horizon, split)
    return {
        "classification": classify(windows),
        "windows": windows,
        "coverage": round(float(coverage.mean()), 3) if len(coverage) else None,
    }


def passes(candidate: dict) -> dict:
    """The pass rule fixed in DECISIONS.md for a candidate score."""
    separates = candidate["significance"][PRIMARY_HORIZON]["classification"] == "separates"
    checks = {"separates_at_1Y": separates}
    for window in ("fit", "holdout"):
        stats = candidate["outcomes"].get(window)
        if not stats:
            checks[f"top_beats_bottom_{window}"] = False
            checks[f"winner_share_above_base_{window}"] = False
            continue
        medians = stats["median_excess_percent"]
        checks[f"top_beats_bottom_{window}"] = medians[-1] > medians[0]
        checks[f"winner_share_above_base_{window}"] = stats["winner_share_percent"][-1] > WINNER_SHARE * 100
    return {"checks": checks, "passes": all(checks.values())}


def size_study(observations: pd.DataFrame, band: str, split: str = SPLIT) -> dict:
    frame = prepare(observations)
    periods = sorted(frame["period"].unique())
    result = {
        "version": STUDY_VERSION,
        "size_band": band,
        "split": split,
        "observations": int(len(frame)),
        "periods": len(periods),
        "first_period": periods[0] if periods else None,
        "last_period": periods[-1] if periods else None,
        "names_per_month_median": int(frame.groupby("period").size().median()) if len(frame) else 0,
        "tickers": int(frame["ticker"].nunique()) if "ticker" in frame else None,
        "countries": frame["country"].value_counts().to_dict() if "country" in frame else {},
        "candidates": {},
        "signals": {},
    }
    for column in CANDIDATES:
        if column not in frame or frame[column].notna().sum() == 0:
            continue
        candidate = {
            "scored_share": round(float(frame[column].notna().mean()), 3),
            "significance": {h: _significance(frame, column, h, split) for h in HORIZONS},
            "outcomes": outcomes(frame, column, PRIMARY_HORIZON, split),
        }
        candidate["rule"] = passes(candidate)
        result["candidates"][column] = candidate
    if all(c in frame for c in CANDIDATES):
        pairs = frame[list(CANDIDATES) + ["period"]].dropna()
        result["candidate_rank_correlation"] = round(float(
            pairs.groupby("period").apply(
                lambda g: g[CANDIDATES[0]].rank().corr(g[CANDIDATES[1]].rank())
            ).mean()
        ), 3) if len(pairs) else None
    for column in SIGNALS:
        if column in frame and frame[column].notna().sum():
            result["signals"][column] = {h: _significance(frame, column, h, split) for h in ("1Y", "6M")}
    winners = [name for name, c in result["candidates"].items() if c["rule"]["passes"]]
    result["passing_candidates"] = winners
    result["forward_candidate"] = (
        max(winners, key=lambda name: abs(
            result["candidates"][name]["significance"][PRIMARY_HORIZON]["windows"]["holdout"]["newey_west_t"]
        )) if winners else None
    )
    return result


def _fmt(value, digits=3):
    if value is None or (isinstance(value, float) and not np.isfinite(value)):
        return "-"
    return f"{value:.{digits}f}"


def render_markdown(result: dict, run_id: str) -> str:
    band = result["size_band"]
    lines = [
        f"# Size study ({band} caps) — backtest {run_id}",
        "",
        f"{result['periods']} month-ends, {result['first_period']} to {result['last_period']}; "
        f"{result['tickers']} tickers, median {result['names_per_month_median']} names a month. "
        f"Fit window before {result['split']}, holdout from it. Rules fixed in DECISIONS.md "
        "(2026-11-04) before the results.",
        "",
        f"**Forward candidate: {result['forward_candidate'] or 'none passes the rule'}**",
        "",
    ]
    for name, candidate in result["candidates"].items():
        lines += [f"## {name}", "", f"Scored share of observations: {candidate['scored_share']:.0%}", "",
                  "| Horizon | Rule | Fit IC | Fit t | Holdout IC | Holdout t |", "|---|---|---|---|---|---|"]
        for horizon, sig in candidate["significance"].items():
            fit, hold = sig["windows"]["fit"], sig["windows"]["holdout"]
            lines.append(f"| {horizon} | {sig['classification']} | {_fmt(fit['mean_ic'])} | "
                         f"{_fmt(fit['newey_west_t'], 1)} | {_fmt(hold['mean_ic'])} | {_fmt(hold['newey_west_t'], 1)} |")
        lines += ["", "1Y outcomes against the benchmark, averaged over months (Q1 lowest score, Q5 highest):", "",
                  "| Window | Statistic | Q1 | Q2 | Q3 | Q4 | Q5 | Top 25 |", "|---|---|---|---|---|---|---|---|"]
        for window in ("fit", "holdout"):
            stats = candidate["outcomes"].get(window)
            if not stats:
                continue
            top = stats["top_25"] or {}
            for label, key, top_key in (("median excess %", "median_excess_percent", "median_excess_percent"),
                                        ("win rate %", "win_rate_percent", "win_rate_percent"),
                                        ("winner share %", "winner_share_percent", "winner_share_percent")):
                values = " | ".join(_fmt(v, 1) for v in stats[key])
                lines.append(f"| {window} | {label} | {values} | {_fmt(top.get(top_key), 1)} |")
        checks = candidate["rule"]["checks"]
        lines += ["", "Pass rule: " + ", ".join(f"{k} {'yes' if v else 'no'}" for k, v in checks.items())
                  + f" → **{'passes' if candidate['rule']['passes'] else 'does not pass'}**", ""]
    if result.get("candidate_rank_correlation") is not None:
        lines += [f"Average monthly rank correlation between the two candidates: "
                  f"{result['candidate_rank_correlation']}", ""]
    lines += ["## Single signals (1Y)", "", "Leads, not findings: about 40 signals are tested at once.", "",
              "| Signal | Rule | Fit IC | Fit t | Holdout IC | Holdout t |", "|---|---|---|---|---|---|"]
    ordered = sorted(result["signals"].items(), key=lambda item: (
        {"separates": 0, "suggestive": 1}.get(item[1]["1Y"]["classification"], 2),
        -abs(item[1]["1Y"]["windows"]["holdout"]["newey_west_t"] or 0)))
    for name, sig in ordered:
        one = sig["1Y"]
        fit, hold = one["windows"]["fit"], one["windows"]["holdout"]
        lines.append(f"| {name} | {one['classification']} | {_fmt(fit['mean_ic'])} | {_fmt(fit['newey_west_t'], 1)} | "
                     f"{_fmt(hold['mean_ic'])} | {_fmt(hold['newey_west_t'], 1)} |")
    lines += ["", "Survivorship: acquired companies are missing; large ones rarely fail. Descriptive of "
              "the backtest universe only.", ""]
    return "\n".join(lines)


def observations_path(output_directory: Path, run_id: str, band: str) -> Path:
    suffix = "" if band == "small" else f"_{band}"
    return Path(output_directory) / f"backtest_observations_{run_id}{suffix}.csv.gz"


def export_size_study(result: dict, run_id: str, output_directory: Path) -> tuple[Path, Path]:
    band = result["size_band"]
    json_path = Path(output_directory) / f"size_study_{run_id}_{band}.json"
    markdown_path = Path(output_directory) / f"size_study_{run_id}_{band}.md"
    json_path.write_text(json.dumps(_clean(result), indent=2), encoding="utf-8")
    markdown_path.write_text(render_markdown(result, run_id), encoding="utf-8")
    return json_path, markdown_path
