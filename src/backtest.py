"""Point-in-time backtest of Discovery Score technical factors.

The backtest replays the configured technical scoring functions at historical
month-ends using only price data available on each date, then measures how the
resulting scores related to subsequent benchmark-relative returns. It never
changes official scores or ranks, and it reports its own structural
limitations so results are not mistaken for a return forecast.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Callable

import numpy as np
import pandas as pd

from src.config import BACKTEST_CONFIG, MAX_MARKET_CAP, MIN_MARKET_CAP, SCORING_CONFIG
from src.liquidity import MINIMUM_AVERAGE_DOLLAR_VOLUME
from src.listings import duplicate_listings
from src.data_sources.base import MarketDataSource
from src.fundamentals_pit import FundamentalHistory
from src.insider_signals import InsiderHistory
from src.scoring import (
    average_dollar_volume,
    score_liquidity,
    score_market_cap,
    score_relative_strength,
    score_sector_bonus,
    score_trend_strength,
    score_volume_acceleration,
)
from src.split_adjustment import SplitHistory
from src.scoring_v2 import (
    PRICE_SIGNALS,
    compute_raw_signals,
    model_configs,
    raw_column,
    score_frame,
)


ProgressCallback = Callable[[str, int, int, str], None]

SHADOW_MODELS = model_configs()
COMPOSITE_COLUMNS = ("technical_score", "discovery_score_static") + tuple(
    model["output_prefix"] for model in SHADOW_MODELS
)
FACTOR_POINT_COLUMNS = (
    "volume_score",
    "relative_strength_score",
    "trend_score",
    "liquidity_score",
)
FACTOR_RAW_COLUMNS = ("volume_ratio", "relative_strength_6m")
V2_RAW_COLUMNS = tuple(raw_column(name) for name in PRICE_SIGNALS)
IC_COLUMNS = (
    COMPOSITE_COLUMNS + FACTOR_POINT_COLUMNS + FACTOR_RAW_COLUMNS + V2_RAW_COLUMNS
)
# Ratio-style point-in-time fundamentals that are meaningful cross-sectionally.
FUNDAMENTAL_IC_COLUMNS = (
    "pit_revenue_growth_ttm",
    "pit_revenue_acceleration",
    "pit_gross_margin_ttm",
    "pit_gross_margin_change",
    "pit_operating_margin_ttm",
    "pit_ocf_margin_ttm",
    "pit_fcf_margin_ttm",
    "pit_cash_conversion",
    "pit_share_change_1y",
    "pit_net_cash_to_market_cap",
    "pit_fcf_yield",
    "pit_earnings_yield",
    "pit_sales_yield",
)
INSIDER_IC_COLUMNS = (
    "ins_purchase_count_short",
    "ins_net_count_short",
    "ins_distinct_buyers_short",
    "ins_officer_purchase_count_short",
    "ins_net_value_to_market_cap_short",
    "ins_cluster_buy_short",
    "ins_purchase_count_long",
    "ins_net_value_to_market_cap_long",
)
INSIDER_LIMITATIONS = (
    "Insider signals use SEC structured Form 4 data sets, which cover U.S. "
    "filers only and are published quarterly with a lag; months after the "
    "last published quarter carry stale or empty insider signals.",
)
FUNDAMENTAL_LIMITATIONS = (
    "Point-in-time fundamentals cover U.S. GAAP filers only; Canadian and IFRS "
    "filers carry no fundamental signals in this backtest.",
    "Historical market capitalization multiplies as-reported shares by the "
    "split-adjusted close, so valuation ratios before a split are approximate.",
)

LIMITATIONS = (
    "Survivorship bias: the universe is taken from a recent completed run, so "
    "companies that delisted before that run are absent from every period.",
    "Market-cap and sector points use the saved run's current values rather "
    "than historical values; technical_score excludes them for that reason.",
    "Returns use adjusted closes in each listing's local currency, ignore "
    "transaction costs, spreads, and slippage, and treat halted names as "
    "unavailable after the configured stale tolerance.",
    "Horizons longer than the rebalance interval overlap, so their period "
    "statistics are not independent observations.",
    "Ties in coarse scores are broken by relative strength and then ticker; "
    "top-N results therefore depend on that deterministic tie-break.",
    "This is a structural validation of the configured screen, not a return "
    "forecast or an investment recommendation.",
)


# Market-cap bands a backtest can replay. "small" is the live universe's band
# and the default; the others measure the same signals on bigger companies,
# which the live run filters out but still records. A band's maximum of None
# has no upper limit.
SIZE_BANDS = {
    "small": (MIN_MARKET_CAP, MAX_MARKET_CAP),
    "mid": (1_000_000_000, 10_000_000_000),
    "large": (10_000_000_000, None),
}


def market_cap_band(config: dict) -> tuple[float, float]:
    """The (minimum, maximum) market cap a config's observations must sit in."""
    minimum, maximum = SIZE_BANDS[config["size_band"]]
    return float(minimum), float("inf") if maximum is None else float(maximum)


# Run rows filtered only for size are still-listed operating companies, which
# a point-in-time universe has to consider at every historical date.
SIZE_FILTER_REASONS = ("Above maximum market cap", "Below minimum market cap")


def build_backtest_universe(
    results: list[dict],
    config: dict | None = None,
) -> list[dict]:
    """Select saved-run rows to replay.

    Rows that passed today's metadata screening alone would define a ten-year
    universe by today's market caps: a company that grew past the cap would
    be missing exactly in the years it was a winner, and one that shrank
    below the floor in the years it lost. So with ``point_in_time_universe``
    (the default) the rows filtered only for size are added too, and each
    month's observations are restricted to companies whose market cap was
    inside the band at that month-end. Turning it off gives the today's-
    universe control.
    """
    config = _validated_config(config)
    statuses = set(config["source_statuses"])
    include_size_filtered = bool(config["point_in_time_universe"])
    # A second listing of the same company would count it twice in every
    # month's cross-section.
    duplicates = duplicate_listings(results)
    universe = {}
    for row in results:
        if str(row.get("ticker") or "").upper() in duplicates:
            continue
        size_filtered = (
            include_size_filtered
            and str(row.get("status")) == "FILTERED"
            and str(row.get("reason_flags") or "").startswith(SIZE_FILTER_REASONS)
        )
        if str(row.get("status")) not in statuses and not size_filtered:
            continue
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker or ticker in universe:
            continue
        universe[ticker] = {
            "ticker": ticker,
            "country": str(row.get("country") or "US").upper(),
            "sector": row.get("sector"),
            "market_cap": _number(row.get("market_cap")),
            "source_status": str(row.get("status")),
            "currency": row.get("currency"),
        }
    return [universe[ticker] for ticker in sorted(universe)]


def collect_price_histories(
    universe: list[dict],
    benchmarks: dict[str, str],
    source: MarketDataSource,
    *,
    period: str,
    max_workers: int = 5,
    progress_callback: ProgressCallback | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, str]]:
    """Collect long price histories with per-company failure isolation."""
    if max_workers < 1:
        raise ValueError("Backtest price workers must be at least 1.")

    benchmark_histories: dict[str, pd.DataFrame] = {}
    errors: dict[str, str] = {}
    benchmark_tickers = sorted({
        benchmarks.get(row["country"], "SPY") for row in universe
    })
    for completed, ticker in enumerate(benchmark_tickers, start=1):
        try:
            benchmark_histories[ticker] = source.get_price_history(ticker, period)
        except Exception as error:  # noqa: BLE001 - isolate provider failures
            errors[ticker] = f"{type(error).__name__}: {error}"
        if progress_callback is not None:
            progress_callback(
                "backtest-benchmarks", completed, len(benchmark_tickers), ticker,
            )

    histories: dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(source.get_price_history, row["ticker"], period):
                row["ticker"]
            for row in universe
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            ticker = futures[future]
            try:
                histories[ticker] = future.result()
            except Exception as error:  # noqa: BLE001 - isolate provider failures
                errors[ticker] = f"{type(error).__name__}: {error}"
            if progress_callback is not None:
                progress_callback(
                    "backtest-prices", completed, len(futures), ticker,
                )
    return histories, benchmark_histories, errors


def collect_fundamental_histories(
    universe: list[dict],
    source,
    *,
    max_workers: int = 2,
    progress_callback: ProgressCallback | None = None,
    config: dict | None = None,
) -> tuple[dict[str, FundamentalHistory], dict[str, str], dict]:
    """Collect point-in-time fundamental histories for U.S. filers."""
    if max_workers < 1:
        raise ValueError("Fundamental collection workers must be at least 1.")
    histories: dict[str, FundamentalHistory] = {}
    errors: dict[str, str] = {}
    us_rows = [row for row in universe if row["country"] == "US"]
    stats = {
        "requested": len(us_rows),
        "skipped_non_us": len(universe) - len(us_rows),
        "with_data": 0,
        "without_data": 0,
        "errors": 0,
    }

    def load(ticker: str) -> FundamentalHistory:
        return FundamentalHistory(source.get_company_facts(ticker), config)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(load, row["ticker"]): row["ticker"] for row in us_rows
        }
        for completed, future in enumerate(as_completed(futures), start=1):
            ticker = futures[future]
            try:
                history = future.result()
            except Exception as error:  # noqa: BLE001 - isolate provider failures
                errors[ticker] = f"{type(error).__name__}: {error}"
                stats["errors"] += 1
            else:
                if history.has_data:
                    histories[ticker] = history
                    stats["with_data"] += 1
                else:
                    stats["without_data"] += 1
            if progress_callback is not None:
                progress_callback(
                    "backtest-fundamentals", completed, len(futures), ticker,
                )
    return histories, errors, stats


def build_insider_histories(
    universe: list[dict],
    index: dict[str, InsiderHistory],
    cik_lookup,
) -> tuple[dict[str, InsiderHistory], dict]:
    """Map U.S. tickers to insider histories through their SEC CIKs."""
    histories: dict[str, InsiderHistory] = {}
    stats = {"requested": 0, "unmapped": 0, "without_data": 0, "with_data": 0}
    for row in universe:
        if row["country"] != "US":
            continue
        stats["requested"] += 1
        cik = cik_lookup(row["ticker"])
        if cik is None:
            stats["unmapped"] += 1
            continue
        history = index.get(str(cik).zfill(10))
        if history is None or not history.has_data:
            stats["without_data"] += 1
            continue
        histories[row["ticker"]] = history
        stats["with_data"] += 1
    return histories, stats


def build_backtest(
    universe: list[dict],
    histories: dict[str, pd.DataFrame],
    benchmark_histories: dict[str, pd.DataFrame],
    benchmarks: dict[str, str],
    run_id: str,
    *,
    config: dict | None = None,
    collection_errors: dict[str, str] | None = None,
    fundamental_histories: dict[str, FundamentalHistory] | None = None,
    fundamental_stats: dict | None = None,
    limit: int | None = None,
    insider_histories: dict[str, InsiderHistory] | None = None,
    insider_stats: dict | None = None,
) -> dict:
    """Replay technical scoring at historical month-ends and measure outcomes."""
    config = _validated_config(config)
    collection_errors = dict(collection_errors or {})
    horizons = config["forward_horizons_days"]
    universe_stats: Counter = Counter()
    fundamental_histories = fundamental_histories or {}
    with_fundamentals = bool(fundamental_histories)
    insider_histories = insider_histories or {}
    with_insiders = bool(insider_histories)
    config["ic_columns"] = (
        list(IC_COLUMNS)
        + (list(FUNDAMENTAL_IC_COLUMNS) if with_fundamentals else [])
        + (list(INSIDER_IC_COLUMNS) if with_insiders else [])
    )

    calendars: dict[str, pd.DatetimeIndex] = {}
    benchmark_frames: dict[str, pd.DataFrame] = {}
    for ticker, frame in benchmark_histories.items():
        normalized = _normalize_history(frame)
        if normalized is None:
            collection_errors[ticker] = "Benchmark history is empty or invalid"
            continue
        benchmark_frames[ticker] = normalized
        calendars[ticker] = normalized.index

    periods = (
        _as_of_period(calendars, config["as_of"]) if config.get("as_of")
        else _rebalance_periods(calendars)
    )
    observations: list[dict] = []
    usable_tickers: set[str] = set()
    skipped: dict[str, int] = {
        "missing_history": 0,
        "missing_benchmark": 0,
        "invalid_history": 0,
    }

    benchmark_slices: dict[tuple[str, str], pd.DataFrame] = {}
    for row in universe:
        ticker = row["ticker"]
        benchmark_ticker = benchmarks.get(row["country"], "SPY")
        if benchmark_ticker not in benchmark_frames:
            skipped["missing_benchmark"] += 1
            continue
        raw = histories.get(ticker)
        if raw is None:
            skipped["missing_history"] += 1
            continue
        history = _normalize_history(raw)
        if history is None:
            skipped["invalid_history"] += 1
            continue

        calendar = calendars[benchmark_ticker]
        benchmark_frame = benchmark_frames[benchmark_ticker]
        aligned_close = history["Close"].reindex(calendar).ffill(
            limit=config["maximum_stale_trading_days"],
        )
        benchmark_close = benchmark_frame["Close"]
        static_market_cap_score = (
            score_market_cap(row["market_cap"])
            if row["market_cap"] is not None
            else 0.0
        )
        static_sector_score = score_sector_bonus(row["sector"])
        fundamental_history = fundamental_histories.get(ticker)
        insider_history = insider_histories.get(ticker)
        # Read from the raw frame: normalization keeps only Close and Volume,
        # and the closes here are adjusted to the frame's download date, so
        # every share count has to be restated into that same basis.
        splits = (
            SplitHistory.from_price_history(raw)
            if config["split_adjust_shares"] else SplitHistory()
        )
        point_in_time = bool(config["point_in_time_universe"])
        band_minimum, band_maximum = market_cap_band(config)
        unit_factor = (
            _share_unit_factor(fundamental_history, history, splits, row["market_cap"])
            if point_in_time else 1.0
        )

        for period_label, period_dates in periods:
            date = period_dates.get(benchmark_ticker)
            if date is None:
                continue
            position = calendar.get_loc(date)
            history_slice = history.loc[:date]
            if len(history_slice) < config["minimum_history_days"]:
                continue
            stale_boundary = calendar[
                max(0, position - config["maximum_stale_trading_days"])
            ]
            if history_slice.index[-1] < stale_boundary:
                continue

            key = (benchmark_ticker, period_label)
            if key not in benchmark_slices:
                benchmark_slices[key] = benchmark_frame.loc[:date]
            benchmark_slice = benchmark_slices[key]

            volume_score, volume_ratio = score_volume_acceleration(history_slice)
            relative_strength_score, relative_strength = score_relative_strength(
                history_slice,
                benchmark_slice,
            )
            trend_score = score_trend_strength(history_slice)
            liquidity_score = score_liquidity(history_slice)
            technical_score = (
                volume_score + relative_strength_score
                + trend_score + liquidity_score
            )
            observation = {
                "period": period_label,
                "date": date.date().isoformat(),
                "ticker": ticker,
                "country": row["country"],
                "sector": row["sector"],
                "benchmark": benchmark_ticker,
                "volume_score": float(volume_score),
                "volume_ratio": _finite(volume_ratio),
                "relative_strength_score": float(relative_strength_score),
                "relative_strength_6m": _finite(relative_strength),
                "trend_score": float(trend_score),
                "liquidity_score": float(liquidity_score),
                "technical_score": float(technical_score),
                "discovery_score_static": float(
                    technical_score + static_market_cap_score + static_sector_score
                ),
                **compute_raw_signals(history_slice),
            }
            start_close = aligned_close.iloc[position]
            if fundamental_history is not None:
                # Historical exchange rates are not replayed, so a filer that
                # reports in another currency from its listing gets no
                # valuation ratios rather than ratios off by the rate.
                same_currency = _same_currency(getattr(fundamental_history, "currency", None), row.get("currency"))
                observation.update(fundamental_history.signals_as_of(
                    date.date(),
                    price=float(start_close) if _positive(start_close) and same_currency else None,
                    splits=splits,
                ))
            if insider_history is not None:
                observation.update(insider_history.signals_as_of(
                    date.date(),
                    market_cap=observation.get("pit_market_cap"),
                ))
            dollar_volume = average_dollar_volume(history_slice)
            observation["average_dollar_volume_30d"] = _finite(dollar_volume)
            floor = float(config["minimum_average_dollar_volume"])
            if floor > 0 and not (
                np.isfinite(dollar_volume) and dollar_volume >= floor
            ):
                universe_stats["below_liquidity_floor"] += 1
                continue
            if point_in_time:
                universe_cap, cap_basis = _universe_market_cap(
                    observation, row["market_cap"], start_close,
                    history["Close"].iloc[-1], unit_factor,
                )
                observation["universe_market_cap"] = universe_cap
                observation["universe_cap_basis"] = cap_basis
                if universe_cap is None or not (
                    band_minimum <= universe_cap <= band_maximum
                ):
                    universe_stats["outside_band"] += 1
                    continue
                universe_stats["inside_band"] += 1
                universe_stats[f"basis_{cap_basis}"] += 1
            for label, days in horizons.items():
                end_position = position + days
                stock_return = None
                benchmark_return = None
                if end_position < len(calendar) and _positive(start_close):
                    end_close = aligned_close.iloc[end_position]
                    if _positive(end_close):
                        stock_return = (end_close / start_close - 1.0) * 100.0
                    benchmark_start = benchmark_close.iloc[position]
                    benchmark_end = benchmark_close.iloc[end_position]
                    if _positive(benchmark_start) and _positive(benchmark_end):
                        benchmark_return = (
                            benchmark_end / benchmark_start - 1.0
                        ) * 100.0
                excess = (
                    stock_return - benchmark_return
                    if stock_return is not None and benchmark_return is not None
                    else None
                )
                observation[f"return_{label}"] = stock_return
                observation[f"benchmark_return_{label}"] = benchmark_return
                observation[f"excess_{label}"] = excess
            observations.append(observation)
            usable_tickers.add(ticker)

    frame = pd.DataFrame(observations)
    frame = _apply_shadow_models(frame)
    period_metrics = _period_metrics(frame, config)
    filter_diagnostics = _filter_diagnostics(frame, config)
    aggregate = _aggregate_metrics(period_metrics, frame, config)

    fundamental_coverage = None
    if with_fundamentals:
        fundamental_coverage = {
            **(fundamental_stats or {}),
            "tickers_with_history": len(fundamental_histories),
            "observations_with_revenue_ttm": (
                int(frame["pit_revenue_ttm"].notna().sum())
                if "pit_revenue_ttm" in frame
                else 0
            ),
        }

    insider_coverage = None
    if with_insiders:
        insider_coverage = {
            **(insider_stats or {}),
            "tickers_with_history": len(insider_histories),
            "observations_with_signals": (
                int(frame["ins_purchase_count_short"].notna().sum())
                if "ins_purchase_count_short" in frame
                else 0
            ),
        }

    return {
        "model_version": config["model_version"],
        "source_run_id": run_id,
        "limit": limit,
        "split_adjust_shares": bool(config["split_adjust_shares"]),
        "point_in_time_universe": bool(config["point_in_time_universe"]),
        "size_band": config["size_band"],
        "market_cap_band": dict(zip(("minimum", "maximum"), SIZE_BANDS[config["size_band"]])),
        "minimum_average_dollar_volume": float(config["minimum_average_dollar_volume"]),
        "universe_band": dict(sorted(universe_stats.items())) or None,
        "config": config,
        "limitations": list(LIMITATIONS)
        + (list(FUNDAMENTAL_LIMITATIONS) if with_fundamentals else [])
        + (list(INSIDER_LIMITATIONS) if with_insiders else []),
        "fundamental_coverage": fundamental_coverage,
        "insider_coverage": insider_coverage,
        "filter_diagnostics": filter_diagnostics,
        "coverage": {
            "universe_tickers": len(universe),
            "collected_tickers": len(histories),
            "usable_tickers": len(usable_tickers),
            "collection_errors": len(collection_errors),
            "skipped": skipped,
            "benchmarks": sorted(benchmark_frames),
            "periods": len(periods),
            "first_period": periods[0][0] if periods else None,
            "last_period": periods[-1][0] if periods else None,
            "observations": int(len(frame)),
            "countries": _counts(frame, "country"),
        },
        "collection_errors": dict(sorted(collection_errors.items())),
        "aggregate": aggregate,
        "periods": period_metrics,
        "official_scores_and_ranks_unchanged": True,
        "_observations": frame,
    }


def export_backtest(
    analysis: dict,
    output_directory: Path,
) -> dict[str, str]:
    """Write deterministic JSON, CSV, and Markdown backtest artifacts."""
    output_directory = Path(output_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    run_id = analysis["source_run_id"]
    frame = analysis["_observations"]
    payload = {
        key: value for key, value in analysis.items() if key != "_observations"
    }
    # Limited runs get their own artifact names so a quick sample never
    # overwrites the full-universe result for the same source run.
    limit = analysis.get("limit")
    stem = f"{run_id}_limit{int(limit)}" if limit else run_id
    # An unadjusted control must never overwrite the real result.
    if analysis.get("split_adjust_shares") is False:
        stem = f"{stem}_unadjusted"
    if analysis.get("point_in_time_universe") is False:
        stem = f"{stem}_static_universe"
    if analysis.get("minimum_average_dollar_volume") == 0:
        stem = f"{stem}_no_liquidity_floor"
    # Other size bands are separate studies, never the live band's result.
    if analysis.get("size_band", "small") != "small":
        stem = f"{stem}_{analysis['size_band']}"

    json_path = output_directory / f"backtest_{stem}.json"
    periods_path = output_directory / f"backtest_periods_{stem}.csv"
    observations_path = (
        output_directory / f"backtest_observations_{stem}.csv.gz"
    )
    summary_path = output_directory / f"backtest_summary_{stem}.md"

    _atomic_json(json_path, payload)
    _atomic_csv(periods_path, _flatten_periods(analysis["periods"]))
    _atomic_observations(observations_path, frame)
    _atomic_text(summary_path, build_backtest_markdown(payload))
    return {
        "backtest_json_path": str(json_path),
        "backtest_periods_csv_path": str(periods_path),
        "backtest_observations_csv_path": str(observations_path),
        "backtest_summary_markdown_path": str(summary_path),
    }


def build_backtest_markdown(analysis: dict) -> str:
    """Render a readable summary of aggregate backtest statistics."""
    coverage = analysis["coverage"]
    aggregate = analysis["aggregate"]
    config = analysis["config"]
    lines = [
        "# Discovery Engine Technical Backtest",
        "",
        f"- Source run: `{analysis['source_run_id']}`",
        f"- Model: `{analysis['model_version']}`",
        f"- Periods: {coverage['periods']} "
        f"({coverage['first_period']} to {coverage['last_period']})",
        f"- Universe / collected / usable tickers: "
        f"{coverage['universe_tickers']} / {coverage['collected_tickers']} / "
        f"{coverage['usable_tickers']}",
        f"- Observations: {coverage['observations']}",
        "",
        "## Rank correlation with forward excess return (Spearman IC)",
        "",
        "| Signal | Horizon | Periods | Mean IC | t-stat | Positive share |",
        "|---|---|---|---|---|---|",
    ]
    for column in config.get("ic_columns", IC_COLUMNS):
        for horizon in config["forward_horizons_days"]:
            stats = aggregate["information_coefficient"].get(column, {}).get(horizon)
            if not stats:
                continue
            lines.append(
                f"| {column} | {horizon} | {stats['periods']} | "
                f"{_fmt(stats['mean'])} | {_fmt(stats['t_stat'])} | "
                f"{_fmt(stats['positive_share_percent'])}% |"
            )
    lines += [
        "",
        "## Forward excess return by score quantile (percentage points)",
        "",
        "Q1 is the lowest-scored fifth of each month's cross-section and Q5 the "
        "highest. Medians and trimmed means (2% tails clipped) describe the "
        "typical outcome; means are dominated by a few extreme rebounds in this "
        "universe and are shown for completeness.",
        "",
    ]
    quantile_labels = " | ".join(
        f"Q{index + 1}" for index in range(config["quantiles"])
    )
    for column in COMPOSITE_COLUMNS:
        lines.append(f"### {column}")
        lines.append("")
        lines.append(f"| Horizon | Statistic | {quantile_labels} | Q{config['quantiles']} - Q1 |")
        lines.append("|" + "---|" * (config["quantiles"] + 3))
        for horizon in config["forward_horizons_days"]:
            stats = aggregate["quantiles"].get(column, {}).get(horizon)
            if not stats:
                continue
            for label, field, spread_key in (
                ("median", "median_excess", "median_spread"),
                ("trimmed mean", "trimmed_mean_excess", None),
                ("win rate %", "win_rate_percent", None),
                ("mean", "mean_excess", "spread"),
            ):
                values = stats.get(field) or []
                cells = " | ".join(_fmt(value) for value in values)
                spread = (
                    stats.get(spread_key) if spread_key else _spread(values)
                )
                lines.append(
                    f"| {horizon} | {label} | {cells} | {_fmt(spread)} |"
                )
        lines.append("")
    lines += [
        "## Top-N selections",
        "",
        "| Signal | N | Horizon | Periods | Mean excess | Median excess | Hit rate | Turnover |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for column in COMPOSITE_COLUMNS:
        for top_n in config["top_n"]:
            for horizon in config["forward_horizons_days"]:
                stats = (
                    aggregate["top_n"].get(column, {}).get(str(top_n), {})
                    .get(horizon)
                )
                if not stats:
                    continue
                turnover = aggregate["turnover"].get(column, {}).get(str(top_n))
                lines.append(
                    f"| {column} | {top_n} | {horizon} | {stats['periods']} | "
                    f"{_fmt(stats['mean_excess'])} | "
                    f"{_fmt(stats.get('median_excess'))} | "
                    f"{_fmt(stats['hit_rate_percent'])}% | "
                    f"{_fmt(turnover)}% |"
                )
    compounded = aggregate.get("compounded")
    if compounded:
        horizon = config["compounding_horizon"]
        lines += [
            "",
            f"## Compounded equal-weight top-N portfolios ({horizon} rebalance)",
            "",
            "| Signal | N | Periods | Portfolio | Matched benchmark | Difference |",
            "|---|---|---|---|---|---|",
        ]
        for column in COMPOSITE_COLUMNS:
            for top_n in config["top_n"]:
                stats = compounded.get(column, {}).get(str(top_n))
                if not stats:
                    continue
                lines.append(
                    f"| {column} | {top_n} | {stats['periods']} | "
                    f"{_fmt(stats['portfolio_return_percent'])}% | "
                    f"{_fmt(stats['benchmark_return_percent'])}% | "
                    f"{_fmt(stats['difference_percent'])}% |"
                )
    diagnostics = analysis.get("filter_diagnostics") or {}
    if diagnostics:
        lines += [
            "",
            "## Exclusion filters: excluded versus retained observations",
            "",
            "Pooled over every month where at least one filter signal was "
            "available. A useful filter leaves the excluded group with the worse "
            "median and win rate.",
            "",
            "| Model | Horizon | Group | Observations | Median excess | Trimmed mean | Win rate |",
            "|---|---|---|---|---|---|---|",
        ]
        for prefix, entry in diagnostics.items():
            for horizon, groups in entry["horizons"].items():
                for label in ("excluded", "retained"):
                    stats = groups.get(label)
                    if not stats:
                        continue
                    lines.append(
                        f"| {prefix} | {horizon} | {label} | {stats['observations']} | "
                        f"{_fmt(stats['median_excess'])} | "
                        f"{_fmt(stats['trimmed_mean_excess'])} | "
                        f"{_fmt(stats['win_rate_percent'])}% |"
                    )
            lines.append("")
            lines.append(f"Rules for {prefix}: " + "; ".join(entry["rules"]) + ".")
    lines += ["", "## Limitations", ""]
    lines += [f"- {item}" for item in analysis["limitations"]]
    lines.append("")
    return "\n".join(lines)


def _period_metrics(frame: pd.DataFrame, config: dict) -> list[dict]:
    if frame.empty:
        return []
    metrics = []
    for period_label, group in frame.groupby("period", sort=True):
        entry = {"period": str(period_label), "observations": int(len(group))}
        for horizon in config["forward_horizons_days"]:
            entry[horizon] = _horizon_metrics(group, horizon, config)
        metrics.append(entry)
    return metrics


def _horizon_metrics(
    group: pd.DataFrame,
    horizon: str,
    config: dict,
) -> dict | None:
    excess_column = f"excess_{horizon}"
    valid = group.dropna(subset=[excess_column])
    if len(valid) < config["minimum_cross_section"]:
        return None
    result = {
        "observations": int(len(valid)),
        "mean_excess": _finite(valid[excess_column].mean()),
        "mean_return": _finite(valid[f"return_{horizon}"].mean()),
        "mean_benchmark_return": _finite(
            valid[f"benchmark_return_{horizon}"].mean()
        ),
        "information_coefficient": {},
        "quantiles": {},
        "top_n": {},
    }
    for column in config.get("ic_columns", IC_COLUMNS):
        if column not in valid:
            result["information_coefficient"][column] = None
            continue
        pair = valid[[column, excess_column]].dropna()
        if len(pair) < config["minimum_cross_section"]:
            result["information_coefficient"][column] = None
            continue
        if pair[column].nunique() < 2:
            result["information_coefficient"][column] = None
            continue
        value = _spearman(pair[column], pair[excess_column])
        result["information_coefficient"][column] = _finite(value)

    for column in COMPOSITE_COLUMNS:
        ranked = _ranked(valid.dropna(subset=[column]), column)
        quantile_count = config["quantiles"]
        if len(ranked) >= quantile_count:
            # Quantiles follow the tie-broken ranking, so the best-ranked row
            # receives the highest order value and lands in the top quantile.
            order = pd.Series(
                np.arange(len(ranked), 0, -1),
                index=ranked.index,
                dtype=float,
            )
            labels = pd.qcut(order, quantile_count, labels=False)
            grouped = ranked.groupby(labels, observed=True)[excess_column]
            means = grouped.mean()
            medians = grouped.median()
            win_rates = grouped.apply(lambda values: float((values > 0).mean() * 100.0))
            trimmed = grouped.apply(_trimmed_mean)
            mean_excess = [
                _finite(means.get(index)) for index in range(quantile_count)
            ]
            median_excess = [
                _finite(medians.get(index)) for index in range(quantile_count)
            ]
            result["quantiles"][column] = {
                "mean_excess": mean_excess,
                "median_excess": median_excess,
                "win_rate_percent": [
                    _finite(win_rates.get(index)) for index in range(quantile_count)
                ],
                "trimmed_mean_excess": [
                    _finite(trimmed.get(index)) for index in range(quantile_count)
                ],
                "spread": _spread(mean_excess),
                "median_spread": _spread(median_excess),
            }
        top_entries = {}
        for top_n in config["top_n"]:
            if len(ranked) < top_n:
                continue
            top = ranked.head(top_n)
            top_entries[str(top_n)] = {
                "mean_excess": _finite(top[excess_column].mean()),
                "median_excess": _finite(top[excess_column].median()),
                "mean_return": _finite(top[f"return_{horizon}"].mean()),
                "mean_benchmark_return": _finite(
                    top[f"benchmark_return_{horizon}"].mean()
                ),
                "hit_rate_percent": _finite(
                    (top[excess_column] > 0).mean() * 100.0
                ),
                "tickers": top["ticker"].tolist(),
            }
        result["top_n"][column] = top_entries
    return result


def _trimmed_mean(values: pd.Series, tail: float = 0.02) -> float:
    """Mean after clipping both tails, so a few extreme rebounds cannot dominate."""
    if values.empty:
        return float("nan")
    lower, upper = values.quantile(tail), values.quantile(1.0 - tail)
    return float(values.clip(lower, upper).mean())


def _spread(values: list[float | None]) -> float | None:
    if not values or values[-1] is None or values[0] is None:
        return None
    return values[-1] - values[0]


def _column_means(rows: list[dict], field: str) -> list[float | None]:
    columns = list(zip(*(row.get(field) or [] for row in rows)))
    return [
        _mean([value for value in values if value is not None])
        for values in columns
    ]


def _spearman(left: pd.Series, right: pd.Series) -> float:
    """Spearman rank correlation as Pearson correlation of average ranks."""
    return float(
        left.rank(method="average").corr(right.rank(method="average"))
    )


def _aggregate_metrics(
    period_metrics: list[dict],
    frame: pd.DataFrame,
    config: dict,
) -> dict:
    horizons = list(config["forward_horizons_days"])
    ic_summary: dict[str, dict] = {}
    for column in config.get("ic_columns", IC_COLUMNS):
        ic_summary[column] = {}
        for horizon in horizons:
            values = [
                entry[horizon]["information_coefficient"].get(column)
                for entry in period_metrics
                if entry.get(horizon)
            ]
            values = [value for value in values if value is not None]
            ic_summary[column][horizon] = _series_summary(values)

    quantile_summary: dict[str, dict] = {}
    top_summary: dict[str, dict] = {}
    for column in COMPOSITE_COLUMNS:
        quantile_summary[column] = {}
        top_summary[column] = {}
        for horizon in horizons:
            rows = [
                entry[horizon]["quantiles"].get(column)
                for entry in period_metrics
                if entry.get(horizon)
            ]
            rows = [row for row in rows if row]
            if rows:
                quantile_summary[column][horizon] = {
                    "periods": len(rows),
                    **{
                        field: _column_means(rows, field)
                        for field in (
                            "mean_excess",
                            "median_excess",
                            "win_rate_percent",
                            "trimmed_mean_excess",
                        )
                    },
                    "spread": _mean([row["spread"] for row in rows]),
                    "median_spread": _mean([row["median_spread"] for row in rows]),
                }
        for top_n in config["top_n"]:
            key = str(top_n)
            top_summary[column][key] = {}
            for horizon in horizons:
                rows = [
                    entry[horizon]["top_n"].get(column, {}).get(key)
                    for entry in period_metrics
                    if entry.get(horizon)
                ]
                rows = [row for row in rows if row]
                if not rows:
                    continue
                top_summary[column][key][horizon] = {
                    "periods": len(rows),
                    "mean_excess": _mean([
                        row["mean_excess"] for row in rows
                        if row["mean_excess"] is not None
                    ]),
                    "median_excess": _mean([
                        row["median_excess"] for row in rows
                        if row.get("median_excess") is not None
                    ]),
                    "hit_rate_percent": _mean([
                        row["hit_rate_percent"] for row in rows
                        if row["hit_rate_percent"] is not None
                    ]),
                }

    return {
        "information_coefficient": ic_summary,
        "quantiles": quantile_summary,
        "top_n": top_summary,
        "turnover": _turnover(period_metrics, config),
        "compounded": _compounded(period_metrics, config),
    }


def _turnover(period_metrics: list[dict], config: dict) -> dict:
    horizon = config["compounding_horizon"]
    summary: dict[str, dict] = {}
    for column in COMPOSITE_COLUMNS:
        summary[column] = {}
        for top_n in config["top_n"]:
            key = str(top_n)
            previous: set[str] | None = None
            rates = []
            for entry in period_metrics:
                stats = (
                    (entry.get(horizon) or {}).get("top_n", {})
                    .get(column, {}).get(key)
                )
                if not stats:
                    continue
                current = set(stats["tickers"])
                if previous is not None and current:
                    rates.append(
                        (1.0 - len(previous & current) / len(current)) * 100.0
                    )
                previous = current
            summary[column][key] = _mean(rates)
    return summary


def _compounded(period_metrics: list[dict], config: dict) -> dict:
    horizon = config["compounding_horizon"]
    summary: dict[str, dict] = {}
    for column in COMPOSITE_COLUMNS:
        summary[column] = {}
        for top_n in config["top_n"]:
            key = str(top_n)
            portfolio = 1.0
            benchmark = 1.0
            periods = 0
            for entry in period_metrics:
                stats = (
                    (entry.get(horizon) or {}).get("top_n", {})
                    .get(column, {}).get(key)
                )
                if (
                    not stats
                    or stats["mean_return"] is None
                    or stats["mean_benchmark_return"] is None
                ):
                    continue
                portfolio *= 1.0 + stats["mean_return"] / 100.0
                benchmark *= 1.0 + stats["mean_benchmark_return"] / 100.0
                periods += 1
            if periods == 0:
                continue
            summary[column][key] = {
                "periods": periods,
                "portfolio_return_percent": round((portfolio - 1.0) * 100.0, 2),
                "benchmark_return_percent": round((benchmark - 1.0) * 100.0, 2),
                "difference_percent": round((portfolio - benchmark) * 100.0, 2),
            }
    return summary


def _share_unit_factor(
    fundamental_history: FundamentalHistory | None,
    history: pd.DataFrame,
    splits: SplitHistory,
    provider_market_cap: float | None,
) -> float:
    """A constant correction for filers whose share count is in other units.

    An ADS that bundles ordinary shares leaves no split to read, so the
    filing's share count times the price is off by the bundling ratio on
    every date. Comparing the derived cap at the end of the series with the
    provider's current cap exposes that ratio. It is only applied when the
    two disagree by more than the reconciliation tolerance, because ordinary
    issuance and the month between the series end and the run also move it.
    """
    if fundamental_history is None or not _positive(provider_market_cap):
        return 1.0
    last_date = history.index[-1]
    last_close = history["Close"].iloc[-1]
    if not _positive(last_close):
        return 1.0
    derived = fundamental_history.signals_as_of(
        last_date.date(), price=float(last_close), splits=splits,
    ).get("pit_market_cap")
    if not _positive(derived):
        return 1.0
    ratio = float(provider_market_cap) / float(derived)
    tolerance = float(
        fundamental_history.config["market_cap_reconciliation_tolerance"]
    )
    return ratio if ratio >= tolerance or ratio <= 1.0 / tolerance else 1.0


def _universe_market_cap(
    observation: dict,
    provider_market_cap: float | None,
    start_close: object,
    last_close: object,
    unit_factor: float,
) -> tuple[float | None, str]:
    """Market cap at an observation date, for the universe band only.

    Filers' split-adjusted share counts known at the date give the market cap
    directly. Without them the provider's current market cap is scaled by
    the split-adjusted price change, which ignores issuance and buybacks in
    between and is labelled as an approximation.
    """
    derived = observation.get("pit_market_cap")
    if _positive(derived):
        return float(derived) * unit_factor, (
            "filed_shares_unit_corrected" if unit_factor != 1.0 else "filed_shares"
        )
    if _positive(provider_market_cap) and _positive(start_close) and _positive(last_close):
        return (
            float(provider_market_cap) * float(start_close) / float(last_close),
            "price_scaled_approximation",
        )
    return None, "unavailable"


def _apply_shadow_models(frame: pd.DataFrame) -> pd.DataFrame:
    """Score each period's cross-section with every configured shadow model."""
    frame = frame.copy()
    for model in SHADOW_MODELS:
        prefix = model["output_prefix"]
        frame[prefix] = np.nan
        frame[f"{prefix}_confidence"] = np.nan
        frame[f"{prefix}_excluded"] = False
    if frame.empty:
        return frame
    for _, group in frame.groupby("period", sort=True):
        for model in SHADOW_MODELS:
            prefix = model["output_prefix"]
            scored = score_frame(group, model)
            frame.loc[group.index, prefix] = scored["score"]
            frame.loc[group.index, f"{prefix}_confidence"] = scored["confidence"]
            frame.loc[group.index, f"{prefix}_excluded"] = scored["excluded"]
    return frame


def _filter_diagnostics(frame: pd.DataFrame, config: dict) -> dict:
    """Compare pooled outcomes of excluded versus retained observations."""
    diagnostics: dict[str, dict] = {}
    if frame.empty:
        return diagnostics
    for model in SHADOW_MODELS:
        if not model["exclusions"]:
            continue
        prefix = model["output_prefix"]
        flag = frame[f"{prefix}_excluded"].astype(bool)
        # Only rows the filters could judge: at least one exclusion signal present.
        judged = pd.Series(False, index=frame.index)
        for rule in model["exclusions"]:
            column = raw_column(rule["signal"])
            if column in frame:
                judged |= frame[column].notna()
        per_horizon = {}
        for horizon in config["forward_horizons_days"]:
            excess = frame[f"excess_{horizon}"]
            per_horizon[horizon] = {
                "excluded": _outcome_summary(excess[judged & flag]),
                "retained": _outcome_summary(excess[judged & ~flag]),
            }
        diagnostics[prefix] = {
            "rules": [rule["reason"] for rule in model["exclusions"]],
            "judged_observations": int(judged.sum()),
            "excluded_observations": int((judged & flag).sum()),
            "horizons": per_horizon,
        }
    return diagnostics


def _outcome_summary(values: pd.Series) -> dict | None:
    values = values.dropna()
    if values.empty:
        return None
    return {
        "observations": int(len(values)),
        "median_excess": _finite(values.median()),
        "trimmed_mean_excess": _finite(_trimmed_mean(values)),
        "win_rate_percent": _finite((values > 0).mean() * 100.0),
    }


def _rebalance_periods(
    calendars: dict[str, pd.DatetimeIndex],
) -> list[tuple[str, dict[str, pd.Timestamp]]]:
    """Return month-end trading dates per benchmark, dropping the open month."""
    by_label: dict[str, dict[str, pd.Timestamp]] = {}
    for ticker, calendar in calendars.items():
        if len(calendar) == 0:
            continue
        series = pd.Series(calendar, index=calendar)
        month_ends = series.groupby(calendar.to_period("M")).max()
        last_label = str(calendar[-1].to_period("M"))
        for period, date in month_ends.items():
            label = str(period)
            if label == last_label:
                continue
            by_label.setdefault(label, {})[ticker] = pd.Timestamp(date)
    return [(label, by_label[label]) for label in sorted(by_label)]


def _as_of_period(
    calendars: dict[str, pd.DatetimeIndex],
    as_of: str,
) -> list[tuple[str, dict[str, pd.Timestamp]]]:
    """One period at the last session on or before ``as_of``, per benchmark.

    Scores a single date with the same code as the month-end replay, which is
    how a forward cohort is scored exactly as its backtest was.
    """
    target = pd.Timestamp(as_of).normalize()
    dates = {}
    for ticker, calendar in calendars.items():
        sessions = calendar[calendar <= target]
        if len(sessions):
            dates[ticker] = pd.Timestamp(sessions[-1])
    return [(target.date().isoformat(), dates)] if dates else []


def _same_currency(reporting: object, listing: object) -> bool:
    """True when statements and prices share a currency (listings default to USD)."""
    reporting = str(reporting or "").upper()
    listing = str(listing or "USD").upper()
    return not reporting or reporting == listing


def _normalize_history(frame: pd.DataFrame) -> pd.DataFrame | None:
    if frame is None or frame.empty:
        return None
    if "Date" in frame.columns:
        dates = frame["Date"]
    elif isinstance(frame.index, pd.DatetimeIndex):
        dates = frame.index.to_series()
    else:
        return None
    if "Close" not in frame.columns:
        return None
    normalized = pd.DataFrame({
        "Close": pd.to_numeric(frame["Close"].to_numpy(), errors="coerce"),
        "Volume": pd.to_numeric(
            frame["Volume"].to_numpy() if "Volume" in frame.columns
            else np.zeros(len(frame)),
            errors="coerce",
        ),
    })
    parsed = pd.to_datetime(dates.to_numpy(), errors="coerce", utc=True)
    normalized.index = pd.DatetimeIndex(parsed.tz_localize(None)).normalize()
    normalized = normalized[~normalized.index.isna()]
    normalized = normalized.dropna(subset=["Close"])
    normalized = normalized[normalized["Close"] > 0]
    normalized = normalized[~normalized.index.duplicated(keep="last")]
    normalized = normalized.sort_index()
    normalized["Volume"] = normalized["Volume"].fillna(0.0)
    if normalized.empty:
        return None
    return normalized


def _ranked(frame: pd.DataFrame, column: str) -> pd.DataFrame:
    return frame.sort_values(
        [column, "relative_strength_6m", "ticker"],
        ascending=[False, False, True],
        na_position="last",
        kind="mergesort",
    )


def _flatten_periods(period_metrics: list[dict]) -> list[dict]:
    rows = []
    for entry in period_metrics:
        for horizon, stats in entry.items():
            if horizon in {"period", "observations"} or not stats:
                continue
            row = {
                "period": entry["period"],
                "horizon": horizon,
                "observations": stats["observations"],
                "mean_excess": stats["mean_excess"],
                "mean_benchmark_return": stats["mean_benchmark_return"],
            }
            for column, value in stats["information_coefficient"].items():
                row[f"ic_{column}"] = value
            for column, quantiles in stats["quantiles"].items():
                row[f"spread_{column}"] = quantiles["spread"]
                row[f"median_spread_{column}"] = quantiles.get("median_spread")
            for column, tops in stats["top_n"].items():
                for top_n, top in tops.items():
                    row[f"top{top_n}_excess_{column}"] = top["mean_excess"]
                    row[f"top{top_n}_hit_rate_{column}"] = top["hit_rate_percent"]
            rows.append(row)
    return rows


def _validated_config(config: dict | None) -> dict:
    merged = {**BACKTEST_CONFIG, **(config or {})}
    merged.setdefault("model_version", "v0.1-technical-point-in-time")
    merged.setdefault("price_history_period", "10y")
    merged.setdefault("source_statuses", ["OK", "FAILED"])
    merged.setdefault("maximum_stale_trading_days", 5)
    merged.setdefault(
        "forward_horizons_days",
        {"1M": 21, "3M": 63, "6M": 126, "1Y": 252},
    )
    merged.setdefault("compounding_horizon", "1M")
    # Measuring the split correction needs a control on the same universe,
    # so the adjustment can be turned off deliberately. On is correct.
    merged.setdefault("split_adjust_shares", True)
    # Choose each month's universe by that month's market cap instead of
    # today's; see build_backtest_universe. On is correct; off reproduces the
    # universe defined by today's market caps, as a control.
    merged.setdefault("point_in_time_universe", True)
    # Names below this 30-day average dollar volume are not tradeable
    # research candidates; 0 turns the floor off, as a control.
    merged.setdefault("minimum_average_dollar_volume", MINIMUM_AVERAGE_DOLLAR_VOLUME)
    # Which market-cap band each month's observations must sit in; see
    # SIZE_BANDS. Only meaningful with point_in_time_universe.
    merged.setdefault("size_band", "small")
    # A single date to score instead of every month-end; None replays them all.
    merged.setdefault("as_of", None)
    if merged["size_band"] not in SIZE_BANDS:
        raise ValueError(f"Backtest size_band must be one of {sorted(SIZE_BANDS)}.")
    if merged["size_band"] != "small" and not merged["point_in_time_universe"]:
        raise ValueError("A size band other than small needs the point-in-time universe.")
    merged.setdefault("top_n", [10, 25, 50, 100])
    merged.setdefault("quantiles", 5)
    merged.setdefault("minimum_cross_section", 50)
    merged.setdefault(
        "minimum_history_days",
        int(SCORING_CONFIG.get("minimum_price_history_days", 200)),
    )

    horizons = merged["forward_horizons_days"]
    if not isinstance(horizons, dict) or not horizons:
        raise ValueError("Backtest forward_horizons_days must be a non-empty mapping.")
    for label, days in horizons.items():
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError(f"Backtest horizon {label!r} must be a positive integer.")
    if merged["compounding_horizon"] not in horizons:
        raise ValueError("Backtest compounding_horizon must be a configured horizon.")
    for name in ("quantiles", "minimum_cross_section", "minimum_history_days"):
        value = merged[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 2:
            raise ValueError(f"Backtest {name} must be an integer of at least 2.")
    stale = merged["maximum_stale_trading_days"]
    if isinstance(stale, bool) or not isinstance(stale, int) or stale < 0:
        raise ValueError("Backtest maximum_stale_trading_days cannot be negative.")
    top_n = merged["top_n"]
    if (
        not isinstance(top_n, list)
        or not top_n
        or any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in top_n)
    ):
        raise ValueError("Backtest top_n must be a non-empty list of positive integers.")
    merged["top_n"] = sorted(set(top_n))
    merged["source_statuses"] = [str(value) for value in merged["source_statuses"]]
    return merged


def _series_summary(values: list[float]) -> dict | None:
    if not values:
        return None
    array = np.asarray(values, dtype=float)
    mean = float(array.mean())
    std = float(array.std(ddof=1)) if len(array) > 1 else None
    t_stat = (
        mean / std * math.sqrt(len(array))
        if std not in (None, 0.0)
        else None
    )
    return {
        "periods": int(len(array)),
        "mean": round(mean, 4),
        "std": round(std, 4) if std is not None else None,
        "t_stat": round(t_stat, 2) if t_stat is not None else None,
        "positive_share_percent": round(float((array > 0).mean() * 100.0), 2),
    }


def _mean(values: list[float]) -> float | None:
    values = [value for value in values if value is not None]
    return round(float(np.mean(values)), 4) if values else None


def _counts(frame: pd.DataFrame, column: str) -> dict:
    if frame.empty or column not in frame:
        return {}
    grouped = frame.drop_duplicates("ticker")[column].value_counts()
    return {str(key): int(value) for key, value in sorted(grouped.items())}


def _positive(value: object) -> bool:
    number = _number(value)
    return number is not None and number > 0


def _finite(value: object) -> float | None:
    number = _number(value)
    return round(number, 4) if number is not None else None


def _number(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(value: object) -> str:
    number = _number(value)
    return f"{number:.2f}" if number is not None else "n/a"


def _atomic_json(path: Path, payload: dict) -> None:
    temporary = _temporary_path(path, ".json")
    try:
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(payload, file, indent=2, sort_keys=True, default=_json_default)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_text(path: Path, text: str) -> None:
    temporary = _temporary_path(path, path.suffix)
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_csv(path: Path, rows: list[dict]) -> None:
    temporary = _temporary_path(path, ".csv")
    fieldnames: list[str] = []
    for row in rows:
        for key in row:
            if key not in fieldnames:
                fieldnames.append(key)
    try:
        with temporary.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_observations(path: Path, frame: pd.DataFrame) -> None:
    temporary = _temporary_path(path, ".csv.gz")
    try:
        frame.to_csv(temporary, index=False, compression="gzip")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _temporary_path(path: Path, suffix: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=suffix, dir=path.parent,
    )
    os.close(descriptor)
    return Path(name)


def _json_default(value):
    if hasattr(value, "item"):
        return value.item()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)
