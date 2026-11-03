"""How the backtest's monthly results vary with market conditions.

Descriptive only. Each backtest month-end is labelled with the same fixed
market-regime-v1 rules a live snapshot uses (``src.market_context``), and the
monthly rank correlations are grouped by label. Nothing here feeds a score,
filter or timing rule, and no regime definition is tuned to the result.

Two questions:
- Does v3's edge depend on the market's state when the screen is formed?
- Does it depend on what the market did next? A signal with a defensive tilt
  looks skilled whenever the market falls, which a short forward record can
  mistake for skill.

The sample has few independent episodes (a handful of corrections and one
bear market since 2017), so the groups are context for reading forward
results, not estimates to act on.
"""

from __future__ import annotations

import math
from pathlib import Path

import pandas as pd

from src import market_context as mc

STUDY_VERSION = "regime-study-v1"
STUDY_SYMBOLS = (mc.MARKETS["us"][0], mc.MARKETS["us_small"][0], mc.VOLATILITY_SYMBOL)
DEFAULT_COMPOSITES = ("score_v3", "score_v2")


def month_end_sessions(periods: list[str], calendar: pd.Series) -> dict[str, pd.Timestamp]:
    """The last trading session of each ``YYYY-MM`` period in ``calendar``."""
    index = calendar.index
    result = {}
    for period in periods:
        start = pd.Timestamp(f"{period}-01")
        end = start + pd.offsets.MonthEnd(0)
        sessions = index[(index >= start) & (index <= end)]
        if len(sessions):
            result[period] = sessions[-1]
    return result


def label_periods(periods: list[str], histories: dict[str, pd.DataFrame | None]) -> pd.DataFrame:
    """market-regime-v1 labels at each period's month-end."""
    closes = {
        symbol: mc.closes_through(histories.get(symbol), pd.Timestamp.max.date())
        for symbol in STUDY_SYMBOLS
    }
    us_symbol, small_symbol = mc.MARKETS["us"][0], mc.MARKETS["us_small"][0]
    sessions = month_end_sessions(periods, closes[us_symbol])
    rows = []
    for period, session in sessions.items():
        us = mc.trend(closes[us_symbol][closes[us_symbol].index <= session])
        small = mc.trend(closes[small_symbol][closes[small_symbol].index <= session])
        vix_series = closes[mc.VOLATILITY_SYMBOL]
        vix = mc.level(vix_series[vix_series.index <= session])
        rows.append({
            "period": period,
            "session": session.date().isoformat(),
            "us": mc.market_regime(us),
            "us_small": mc.market_regime(small),
            "volatility": mc.volatility_regime(vix),
            "us_drawdown_percent": us.get("drawdown_from_high_percent"),
            "vix": vix.get("value"),
        })
    return pd.DataFrame(rows)


def _ic_group(values: pd.Series) -> dict:
    values = values.dropna()
    n = int(len(values))
    if n == 0:
        return {"months": 0}
    return {
        "months": n,
        "mean_ic": round(float(values.mean()), 4),
        "median_ic": round(float(values.median()), 4),
        "positive_percent": round(100.0 * float((values > 0).mean()), 1),
    }


def episodes(labels: pd.Series) -> dict[str, int]:
    """How many separate runs of consecutive months each label has."""
    counts: dict[str, int] = {}
    previous = None
    for label in labels:
        if label != previous and isinstance(label, str):
            counts[label] = counts.get(label, 0) + 1
        previous = label
    return counts


def study(
    periods: pd.DataFrame,
    histories: dict[str, pd.DataFrame | None],
    composites: tuple[str, ...] = DEFAULT_COMPOSITES,
) -> dict:
    """Group the backtest's per-period ICs by market condition."""
    labels = label_periods(sorted(periods["period"].astype(str).unique()), histories)
    frame = periods.copy()
    frame["period"] = frame["period"].astype(str)
    frame = frame.merge(labels, on="period", how="left")
    composites = tuple(c for c in composites if f"ic_{c}" in frame)
    result = {
        "version": STUDY_VERSION,
        "regime_version": mc.REGIME_VERSION,
        "periods": int(labels.shape[0]),
        "first_period": labels["period"].min() if len(labels) else None,
        "last_period": labels["period"].max() if len(labels) else None,
        "episodes": {
            dimension: episodes(labels.sort_values("period")[dimension])
            for dimension in ("us", "us_small", "volatility")
        },
        "months_by_label": {
            dimension: {k: int(v) for k, v in labels[dimension].value_counts(dropna=False).items() if isinstance(k, str)}
            for dimension in ("us", "us_small", "volatility")
        },
        "horizons": {},
        "limitations": [
            "Few independent episodes: groups are context for reading forward results, not estimates.",
            "Overlapping forward horizons make consecutive months' ICs dependent.",
            "Labels are fixed market-regime-v1 rules, applied without tuning.",
            "The backtest's universe and survivorship caveats apply to every figure.",
        ],
    }
    for horizon, group in frame.groupby("horizon", sort=False):
        entry: dict = {}
        for composite in composites:
            column = group[f"ic_{composite}"]
            by_state = {
                dimension: {
                    label: _ic_group(column[group[dimension] == label])
                    for label in sorted(group[dimension].dropna().unique())
                }
                for dimension in ("us", "us_small", "volatility")
            }
            benchmark = pd.to_numeric(group["mean_benchmark_return"], errors="coerce")
            usable = column.notna() & benchmark.notna()
            correlation = (
                float(pd.Series(column[usable]).rank().corr(pd.Series(benchmark[usable]).rank()))
                if usable.sum() >= 3 else None
            )
            entry[composite] = {
                "all": _ic_group(column),
                "by_state_at_formation": by_state,
                "by_market_next": {
                    "market_fell": _ic_group(column[benchmark < 0]),
                    "market_rose": _ic_group(column[benchmark >= 0]),
                },
                "ic_vs_benchmark_return_rank_correlation": (
                    round(correlation, 3) if correlation is not None and math.isfinite(correlation) else None
                ),
            }
        result["horizons"][str(horizon)] = entry
    return result


def render_markdown(result: dict, run_id: str) -> str:
    lines = [
        f"# Market regime study — backtest {run_id}",
        "",
        f"{result['periods']} month-ends, {result['first_period']} to {result['last_period']}. "
        f"Labels: {result['regime_version']} (fixed rules, no tuning). Descriptive only.",
        "",
        "Episodes (separate runs of consecutive months):",
        "",
    ]
    for dimension, counts in result["episodes"].items():
        months = result["months_by_label"][dimension]
        parts = ", ".join(f"{label} {counts[label]} ({months.get(label, 0)} months)" for label in sorted(counts))
        lines.append(f"- {dimension}: {parts}")
    for horizon, entry in result["horizons"].items():
        lines += ["", f"## {horizon}", ""]
        for composite, stats in entry.items():
            lines += [
                f"### {composite}",
                "",
                "| Group | Months | Mean IC | Median IC | Positive |",
                "|---|---|---|---|---|",
                _row("all months", stats["all"]),
            ]
            for dimension, groups in stats["by_state_at_formation"].items():
                for label, group in groups.items():
                    lines.append(_row(f"{dimension}: {label}", group))
            for label, group in stats["by_market_next"].items():
                lines.append(_row(f"next {horizon}: {label.replace('_', ' ')}", group))
            lines += [
                "",
                f"Rank correlation between the month's IC and the benchmark's return over "
                f"the same {horizon}: {stats['ic_vs_benchmark_return_rank_correlation']}",
                "",
            ]
    lines += ["## Limitations", ""] + [f"- {item}" for item in result["limitations"]] + [""]
    return "\n".join(lines)


def _row(label: str, group: dict) -> str:
    if not group.get("months"):
        return f"| {label} | 0 | - | - | - |"
    return (f"| {label} | {group['months']} | {group['mean_ic']:.3f} | "
            f"{group['median_ic']:.3f} | {group['positive_percent']:.0f}% |")


def load_periods(output_directory: Path, run_id: str) -> pd.DataFrame:
    path = Path(output_directory) / f"backtest_periods_{run_id}.csv"
    if not path.is_file():
        raise FileNotFoundError(f"No backtest periods file: {path.name}. Run --backtest-run first.")
    return pd.read_csv(path)
