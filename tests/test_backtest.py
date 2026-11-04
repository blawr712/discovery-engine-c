import gzip
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from src.backtest import (
    build_backtest,
    build_backtest_universe,
    build_backtest_markdown,
    collect_price_histories,
    export_backtest,
)
from src.data_sources.base import MarketDataSource


CONFIG = {
    # Most fixtures test scoring mechanics on a fixed universe; the
    # point-in-time universe has its own tests below.
    "point_in_time_universe": False,
    "forward_horizons_days": {"1M": 21, "3M": 63},
    "compounding_horizon": "1M",
    "top_n": [5, 10],
    "quantiles": 4,
    "minimum_cross_section": 20,
    "minimum_history_days": 200,
    "maximum_stale_trading_days": 5,
}


def _calendar(days: int) -> pd.DatetimeIndex:
    return pd.bdate_range("2020-01-01", periods=days)


def _history(closes: np.ndarray, volume: float, calendar: pd.DatetimeIndex) -> pd.DataFrame:
    return pd.DataFrame({
        "Date": calendar[: len(closes)],
        "Close": closes,
        "Volume": [volume] * len(closes),
    })


def _synthetic_universe(ticker_count: int = 40, days: int = 700):
    """Build tickers whose future returns follow their momentum rank."""
    calendar = _calendar(days)
    rng = np.random.default_rng(7)
    benchmark = _history(
        100.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.005, days)),
        5_000_000,
        calendar,
    )
    universe = []
    histories = {}
    for index in range(ticker_count):
        ticker = f"T{index:02d}"
        drift = 0.0002 + index * 0.0002
        closes = 10.0 * np.cumprod(
            1.0 + rng.normal(drift, 0.01, days) + drift
        )
        universe.append({
            "ticker": ticker,
            "country": "US",
            "sector": "Technology",
            "market_cap": 100_000_000,
            "source_status": "OK",
        })
        histories[ticker] = _history(closes, 1_000_000, calendar)
    return universe, histories, {"SPY": benchmark}


class FakeSource(MarketDataSource):
    def __init__(self, histories, failing=()):
        self.histories = histories
        self.failing = set(failing)
        self.calls = []

    def get_stock_data(self, ticker: str) -> dict:
        raise AssertionError("Backtest must not request metadata.")

    def get_price_history(self, ticker: str, period: str = "1y"):
        self.calls.append((ticker, period))
        if ticker in self.failing:
            raise RuntimeError("provider unavailable")
        return self.histories[ticker]


class BacktestUniverseTests(unittest.TestCase):
    def test_selects_screened_rows_and_deduplicates(self):
        results = [
            {"ticker": "bbb", "status": "OK", "country": "us", "market_cap": 5e7},
            {"ticker": "AAA", "status": "FAILED", "country": "CA", "sector": "Energy"},
            {"ticker": "AAA", "status": "OK"},
            {"ticker": "CCC", "status": "FILTERED"},
            {"ticker": "DDD", "status": "ERROR"},
            {"ticker": "", "status": "OK"},
        ]

        universe = build_backtest_universe(results, CONFIG)

        self.assertEqual(
            [(row["ticker"], row["country"], row["source_status"]) for row in universe],
            [("AAA", "CA", "FAILED"), ("BBB", "US", "OK")],
        )
        self.assertEqual(universe[1]["market_cap"], 5e7)
        self.assertIsNone(universe[0]["market_cap"])


class CollectionTests(unittest.TestCase):
    def test_collects_benchmarks_then_tickers_with_isolation(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=3)
        source = FakeSource({**histories, **benchmarks}, failing={"T01"})
        progress = []

        collected, benchmark_histories, errors = collect_price_histories(
            universe,
            {"US": "SPY"},
            source,
            period="10y",
            max_workers=2,
            progress_callback=lambda *args: progress.append(args),
        )

        self.assertEqual(sorted(collected), ["T00", "T02"])
        self.assertEqual(list(benchmark_histories), ["SPY"])
        self.assertIn("RuntimeError", errors["T01"])
        self.assertEqual(source.calls[0], ("SPY", "10y"))
        self.assertTrue(all(period == "10y" for _, period in source.calls))
        self.assertEqual(progress[0][0], "backtest-benchmarks")
        self.assertEqual(progress[-1][:3], ("backtest-prices", 3, 3))

    def test_rejects_invalid_worker_count(self):
        with self.assertRaises(ValueError):
            collect_price_histories([], {}, FakeSource({}), period="10y", max_workers=0)


class BacktestAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.universe, self.histories, self.benchmarks = _synthetic_universe()
        self.analysis = build_backtest(
            self.universe,
            self.histories,
            self.benchmarks,
            {"US": "SPY"},
            "RUN1",
            config=CONFIG,
        )

    def test_uses_only_point_in_time_history_and_drops_open_month(self):
        coverage = self.analysis["coverage"]
        frame = self.analysis["_observations"]
        calendar = _calendar(700)

        self.assertEqual(coverage["usable_tickers"], 40)
        self.assertEqual(coverage["universe_tickers"], 40)
        self.assertGreater(coverage["periods"], 12)
        self.assertNotEqual(coverage["last_period"], str(calendar[-1].to_period("M")))
        # Every observation date is the last trading day of its month.
        dates = pd.to_datetime(frame["date"])
        self.assertTrue((dates.dt.to_period("M").astype(str) == frame["period"]).all())
        # The earliest period must leave at least 200 sessions of history.
        first_date = dates.min()
        self.assertGreaterEqual(calendar.get_loc(first_date) + 1, 200)

    def test_forward_returns_are_measured_from_the_rebalance_date(self):
        frame = self.analysis["_observations"]
        calendar = _calendar(700)
        row = frame.iloc[0]
        history = self.histories[row["ticker"]]
        start = calendar.get_loc(pd.Timestamp(row["date"]))
        expected = (history["Close"].iloc[start + 21] / history["Close"].iloc[start] - 1) * 100
        self.assertAlmostEqual(row["return_1M"], expected, places=6)
        benchmark = self.benchmarks["SPY"]
        expected_benchmark = (
            benchmark["Close"].iloc[start + 21] / benchmark["Close"].iloc[start] - 1
        ) * 100
        self.assertAlmostEqual(row["benchmark_return_1M"], expected_benchmark, places=6)
        self.assertAlmostEqual(row["excess_1M"], expected - expected_benchmark, places=6)
        # The final periods cannot see 63 sessions ahead and must be null.
        last = frame[frame["period"] == frame["period"].max()]
        self.assertTrue(last["excess_3M"].isna().all())

    def test_momentum_driven_universe_produces_positive_ic_and_spread(self):
        ic = self.analysis["aggregate"]["information_coefficient"]
        self.assertGreater(ic["technical_score"]["1M"]["mean"], 0.2)
        self.assertGreater(ic["relative_strength_6m"]["1M"]["t_stat"], 3)
        spread = self.analysis["aggregate"]["quantiles"]["technical_score"]["1M"]
        self.assertEqual(len(spread["mean_excess"]), 4)
        self.assertGreater(spread["spread"], 0)
        self.assertEqual(len(spread["median_excess"]), 4)
        self.assertEqual(len(spread["win_rate_percent"]), 4)
        self.assertEqual(len(spread["trimmed_mean_excess"]), 4)
        self.assertGreater(spread["median_spread"], 0)
        self.assertTrue(all(0 <= v <= 100 for v in spread["win_rate_percent"]))
        top_stats = self.analysis["aggregate"]["top_n"]["technical_score"]["5"]["1M"]
        self.assertIsNotNone(top_stats["median_excess"])
        top = self.analysis["aggregate"]["top_n"]["technical_score"]["5"]["1M"]
        self.assertGreater(top["hit_rate_percent"], 50)
        compounded = self.analysis["aggregate"]["compounded"]["technical_score"]["5"]
        self.assertGreater(compounded["difference_percent"], 0)
        turnover = self.analysis["aggregate"]["turnover"]["technical_score"]["5"]
        self.assertGreaterEqual(turnover, 0)
        self.assertLessEqual(turnover, 100)

    def test_shadow_score_v2_is_scored_per_period_and_evaluated(self):
        frame = self.analysis["_observations"]
        self.assertIn("score_v2", frame.columns)
        self.assertIn("v2_momentum_long", frame.columns)
        self.assertTrue(frame["score_v2"].notna().all())
        # Percentile blends stay within 0-100 inside every period.
        self.assertLessEqual(frame["score_v2"].max(), 100.0)
        self.assertGreaterEqual(frame["score_v2"].min(), 0.0)
        ic = self.analysis["aggregate"]["information_coefficient"]
        self.assertGreater(ic["score_v2"]["1M"]["mean"], 0.2)
        self.assertIn("v2_momentum_long", ic)
        self.assertIn("score_v2", self.analysis["aggregate"]["quantiles"])
        self.assertIn("score_v2", self.analysis["aggregate"]["top_n"])
        # Score v3 needs fundamentals; without them it stays below its
        # confidence gate and is null everywhere but still reported.
        self.assertIn("score_v3", frame.columns)
        self.assertTrue(frame["score_v3"].isna().all())
        self.assertIn("score_v3", ic)
        self.assertIsNone(ic["score_v3"]["1M"])

    def test_static_factors_are_excluded_from_technical_score(self):
        frame = self.analysis["_observations"]
        difference = frame["discovery_score_static"] - frame["technical_score"]
        self.assertTrue((difference > 0).all())
        self.assertLessEqual(frame["technical_score"].max(), 75)

    def test_periods_below_minimum_cross_section_are_null(self):
        analysis = build_backtest(
            self.universe[:10],
            self.histories,
            self.benchmarks,
            {"US": "SPY"},
            "RUN1",
            config=CONFIG,
        )
        self.assertTrue(all(entry["1M"] is None for entry in analysis["periods"]))
        self.assertIsNone(
            analysis["aggregate"]["information_coefficient"]["technical_score"]["1M"]
        )

    def test_reports_missing_and_invalid_histories(self):
        universe = self.universe[:3] + [
            {"ticker": "CA1", "country": "CA", "sector": None, "market_cap": None,
             "source_status": "OK"},
        ]
        histories = {
            "T00": self.histories["T00"],
            "T01": pd.DataFrame(),
            "CA1": self.histories["T02"],
        }
        analysis = build_backtest(
            universe, histories, self.benchmarks, {"US": "SPY", "CA": "XIU.TO"},
            "RUN1", config=CONFIG, collection_errors={"T02": "RuntimeError: x"},
        )
        coverage = analysis["coverage"]
        self.assertEqual(coverage["skipped"], {
            "missing_history": 1,
            "missing_benchmark": 1,
            "invalid_history": 1,
        })
        self.assertEqual(coverage["collection_errors"], 1)
        self.assertEqual(coverage["usable_tickers"], 1)

    def test_rejects_invalid_configuration(self):
        for override in (
            {"forward_horizons_days": {}},
            {"forward_horizons_days": {"1M": 0}},
            {"compounding_horizon": "9M"},
            {"quantiles": 1},
            {"top_n": []},
            {"maximum_stale_trading_days": -1},
        ):
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    build_backtest(
                        self.universe, self.histories, self.benchmarks,
                        {"US": "SPY"}, "RUN1", config={**CONFIG, **override},
                    )


class FundamentalIntegrationTests(unittest.TestCase):
    def test_point_in_time_fundamentals_join_observations_and_ic(self):
        from datetime import date as _date

        class FakeHistory:
            has_data = True

            def __init__(self, growth):
                self.growth = growth
                self.calls = []

            def signals_as_of(self, as_of, price=None, splits=None):
                self.calls.append((as_of, price))
                assert splits is not None, "backtest must pass split history"
                return {
                    "pit_revenue_ttm": 1000.0,
                    "pit_revenue_growth_ttm": self.growth,
                    "pit_fcf_yield": None,
                    "pit_report_age_days": 30.0,
                }

        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        fundamentals = {
            row["ticker"]: FakeHistory(growth=index / 25)
            for index, row in enumerate(universe)
        }
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config=CONFIG, fundamental_histories=fundamentals,
            fundamental_stats={"requested": 25, "with_data": 25},
        )
        frame = analysis["_observations"]
        self.assertIn("pit_revenue_growth_ttm", frame.columns)
        self.assertTrue(frame["pit_revenue_ttm"].notna().all())
        first_call = fundamentals["T00"].calls[0]
        self.assertIsInstance(first_call[0], _date)
        self.assertGreater(first_call[1], 0)
        ic = analysis["aggregate"]["information_coefficient"]
        self.assertIn("pit_revenue_growth_ttm", ic)
        self.assertIsNotNone(ic["pit_revenue_growth_ttm"]["1M"])
        self.assertIn("pit_fcf_yield", ic)  # present but all-null -> no periods
        self.assertIsNone(ic["pit_fcf_yield"]["1M"])
        self.assertNotIn("pit_report_age_days", ic)
        coverage = analysis["fundamental_coverage"]
        self.assertEqual(coverage["tickers_with_history"], 25)
        # Growth is an exclusion signal for score_v3: the top quintile is
        # excluded and the diagnostics compare excluded with retained rows.
        diagnostics = analysis["filter_diagnostics"]["score_v3"]
        self.assertGreater(diagnostics["excluded_observations"], 0)
        self.assertLess(diagnostics["excluded_observations"], diagnostics["judged_observations"])
        self.assertIsNotNone(diagnostics["horizons"]["1M"]["excluded"])
        self.assertIsNotNone(diagnostics["horizons"]["1M"]["retained"])
        self.assertEqual(coverage["observations_with_revenue_ttm"], len(frame))
        self.assertTrue(any("U.S. GAAP" in item for item in analysis["limitations"]))
        markdown = build_backtest_markdown(
            {k: v for k, v in analysis.items() if k != "_observations"}
        )
        self.assertIn("pit_revenue_growth_ttm", markdown)
        self.assertIn("Exclusion filters", markdown)

    def test_without_fundamentals_no_fundamental_columns_or_caveats(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG,
        )
        self.assertIsNone(analysis["fundamental_coverage"])
        self.assertNotIn("pit_revenue_growth_ttm", analysis["_observations"].columns)
        self.assertFalse(any("U.S. GAAP" in item for item in analysis["limitations"]))

    def test_collects_us_histories_with_isolation(self):
        from src.backtest import collect_fundamental_histories

        class FakeSource:
            def get_company_facts(self, ticker):
                if ticker == "BAD":
                    raise RuntimeError("boom")
                facts = {"revenue": [
                    {"start": "2025-01-01", "end": "2025-03-31",
                     "filed": "2025-05-01", "val": 1.0},
                ]} if ticker == "GOOD" else {}
                return {"ticker": ticker, "facts": facts}

        universe = [
            {"ticker": "GOOD", "country": "US"},
            {"ticker": "EMPTY", "country": "US"},
            {"ticker": "BAD", "country": "US"},
            {"ticker": "CA1", "country": "CA"},
        ]
        histories, errors, stats = collect_fundamental_histories(
            universe, FakeSource(), max_workers=2,
        )
        self.assertEqual(list(histories), ["GOOD"])
        self.assertIn("RuntimeError", errors["BAD"])
        self.assertEqual(stats, {
            "requested": 3, "skipped_non_us": 1, "with_data": 1,
            "without_data": 1, "errors": 1,
        })


class InsiderIntegrationTests(unittest.TestCase):
    def test_insider_histories_join_observations_and_ic(self):
        from src.backtest import build_insider_histories
        from src.insider_signals import InsiderHistory

        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        universe.append({"ticker": "CA1", "country": "CA", "sector": None,
                         "market_cap": None, "source_status": "OK"})

        class FakeHistory:
            has_data = True

            def __init__(self, strength):
                self.strength = strength

            def signals_as_of(self, as_of, market_cap=None):
                return {"ins_purchase_count_short": float(self.strength),
                        "ins_cluster_buy_short": 1.0 if self.strength > 12 else 0.0,
                        "ins_data_through": "2026-03-31"}

        index = {f"{i:010d}": FakeHistory(i) for i in range(1, 26)}
        lookup = lambda t: (f"{int(t[1:]) + 1:010d}" if t != "T00" else None)  # noqa: E731
        insider_histories, stats = build_insider_histories(universe, index, lookup)
        self.assertEqual(stats, {"requested": 25, "unmapped": 1, "without_data": 0, "with_data": 24})
        self.assertNotIn("CA1", insider_histories)

        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY", "CA": "XIU.TO"}, "RUN1",
            config=CONFIG, insider_histories=insider_histories,
            insider_stats={**stats, "data_through": "2026-03-31"},
        )
        frame = analysis["_observations"]
        self.assertIn("ins_purchase_count_short", frame.columns)
        ic = analysis["aggregate"]["information_coefficient"]
        self.assertIn("ins_purchase_count_short", ic)
        self.assertIsNotNone(ic["ins_purchase_count_short"]["1M"])
        self.assertNotIn("ins_data_through", ic)
        self.assertEqual(analysis["insider_coverage"]["tickers_with_history"], 24)
        self.assertTrue(any("Form 4" in item for item in analysis["limitations"]))
        self.assertIsNone(analysis["fundamental_coverage"])


class ExportTests(unittest.TestCase):
    def test_limited_runs_use_distinct_artifact_names(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "point_in_time_universe": True}, limit=25,
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
            self.assertTrue(paths["backtest_json_path"].endswith("backtest_RUN1_limit25.json"))
            self.assertTrue(
                paths["backtest_summary_markdown_path"].endswith("backtest_summary_RUN1_limit25.md")
            )
            payload = json.loads(Path(paths["backtest_json_path"]).read_text("utf-8"))
            self.assertEqual(payload["limit"], 25)

    def test_exports_deterministic_artifacts(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG,
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
            payload = json.loads(Path(paths["backtest_json_path"]).read_text("utf-8"))
            self.assertNotIn("_observations", payload)
            self.assertTrue(payload["official_scores_and_ranks_unchanged"])
            self.assertEqual(payload["source_run_id"], "RUN1")
            self.assertTrue(payload["limitations"])
            periods = pd.read_csv(paths["backtest_periods_csv_path"])
            self.assertIn("ic_technical_score", periods.columns)
            self.assertIn("top5_excess_technical_score", periods.columns)
            with gzip.open(paths["backtest_observations_csv_path"], "rt") as file:
                observations = pd.read_csv(file)
            self.assertEqual(len(observations), payload["coverage"]["observations"])
            markdown = Path(paths["backtest_summary_markdown_path"]).read_text("utf-8")
            self.assertIn("Spearman IC", markdown)
            self.assertIn("## Limitations", markdown)
            self.assertEqual(markdown, build_backtest_markdown(payload))
            leftovers = [
                name for name in Path(directory).iterdir() if name.name.startswith(".")
            ]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()


class SplitAdjustmentSwitchTests(unittest.TestCase):
    """The adjustment is on by default and can be turned off for a control."""

    def test_default_config_enables_adjustment(self):
        from src.backtest import _validated_config

        self.assertTrue(_validated_config(None)["split_adjust_shares"])
        self.assertFalse(
            _validated_config({"split_adjust_shares": False})["split_adjust_shares"]
        )

    def test_unadjusted_control_gets_its_own_artifact_names(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "split_adjust_shares": False, "point_in_time_universe": True},
        )
        self.assertFalse(analysis["split_adjust_shares"])
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))

        self.assertTrue(
            paths["backtest_json_path"].endswith("backtest_RUN1_unadjusted.json")
        )
        self.assertIn("_unadjusted", paths["backtest_observations_csv_path"])

    def test_adjusted_run_keeps_the_plain_name(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config={**CONFIG, "point_in_time_universe": True},
        )
        self.assertTrue(analysis["split_adjust_shares"])
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))

        self.assertTrue(paths["backtest_json_path"].endswith("backtest_RUN1.json"))


class PointInTimeUniverseTests(unittest.TestCase):
    """Each month's universe is chosen by that month's market cap."""

    def test_universe_adds_size_filtered_rows_only_when_enabled(self):
        results = [
            {"ticker": "IN", "status": "OK", "market_cap": 5e8},
            {"ticker": "BIG", "status": "FILTERED", "market_cap": 3e9,
             "reason_flags": "Above maximum market cap"},
            {"ticker": "TINY", "status": "FILTERED", "market_cap": 4e6,
             "reason_flags": "Below minimum market cap"},
            {"ticker": "SHELL", "status": "FILTERED", "market_cap": 5e7,
             "reason_flags": "Excluded industry: Shell Companies"},
            {"ticker": "FUND", "status": "FILTERED", "market_cap": 5e7,
             "reason_flags": "Excluded quote type: ETF"},
        ]
        static = [row["ticker"] for row in build_backtest_universe(results, CONFIG)]
        dynamic = [
            row["ticker"] for row in build_backtest_universe(
                results, {**CONFIG, "point_in_time_universe": True},
            )
        ]
        self.assertEqual(static, ["IN"])
        self.assertEqual(dynamic, ["BIG", "IN", "TINY"])

    def test_observations_outside_the_band_are_dropped(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        # A stock filtered today for being too big: worth 1.5B at the end of
        # its series, so the price-scaled cap was inside the band while its
        # price was below two thirds of the final close.
        grower = histories["T24"].copy()
        closes = np.linspace(1.0, 30.0, len(grower))
        grower["Close"] = closes
        histories["T24"] = grower
        universe[24] = {**universe[24], "market_cap": 1.5e9, "source_status": "FILTERED"}
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "point_in_time_universe": True},
        )
        frame = analysis["_observations"]
        grower_rows = frame[frame["ticker"] == "T24"]
        self.assertFalse(grower_rows.empty)
        caps = grower_rows["universe_market_cap"]
        self.assertTrue((caps <= 1_000_000_000).all())
        self.assertTrue((caps >= 10_000_000).all())
        self.assertEqual(set(grower_rows["universe_cap_basis"]), {"price_scaled_approximation"})
        # Months where it had grown past the cap are gone.
        last_kept = grower_rows["date"].max()
        self.assertLess(last_kept, frame["date"].max())
        self.assertTrue(analysis["point_in_time_universe"])
        self.assertGreater(analysis["universe_band"]["outside_band"], 0)

    def test_point_in_time_is_the_default(self):
        from src.backtest import _validated_config

        self.assertTrue(_validated_config(None)["point_in_time_universe"])

    def test_disabled_flag_keeps_every_observation(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG,
        )
        self.assertFalse(analysis["point_in_time_universe"])
        self.assertIsNone(analysis["universe_band"])
        self.assertNotIn("universe_market_cap", analysis["_observations"])

    def test_the_static_control_gets_its_own_names(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG,
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
        self.assertTrue(
            paths["backtest_json_path"].endswith("backtest_RUN1_static_universe.json")
        )

    def test_point_in_time_runs_keep_the_plain_names(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "point_in_time_universe": True},
        )
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
        self.assertTrue(paths["backtest_json_path"].endswith("backtest_RUN1.json"))


class UniverseMarketCapTests(unittest.TestCase):
    def test_filed_shares_win_and_unit_factor_applies(self):
        from src.backtest import _universe_market_cap

        cap, basis = _universe_market_cap({"pit_market_cap": 2e7}, 4e8, 5.0, 10.0, 20.0)
        self.assertEqual((cap, basis), (4e8, "filed_shares_unit_corrected"))
        cap, basis = _universe_market_cap({"pit_market_cap": 2e7}, 4e8, 5.0, 10.0, 1.0)
        self.assertEqual((cap, basis), (2e7, "filed_shares"))

    def test_price_scaled_fallback_and_unavailable(self):
        from src.backtest import _universe_market_cap

        cap, basis = _universe_market_cap({}, 4e8, 5.0, 10.0, 1.0)
        self.assertEqual((cap, basis), (2e8, "price_scaled_approximation"))
        self.assertEqual(_universe_market_cap({}, None, 5.0, 10.0, 1.0), (None, "unavailable"))

    def test_unit_factor_detects_a_bundled_ads(self):
        from src.backtest import _share_unit_factor
        from src.split_adjustment import SplitHistory

        class History:
            config = {"market_cap_reconciliation_tolerance": 2.0}

            def __init__(self, cap):
                self.cap = cap

            def signals_as_of(self, *args, **kwargs):
                return {"pit_market_cap": self.cap}

        frame = pd.DataFrame({"Close": [10.0]}, index=pd.DatetimeIndex(["2026-09-17"]))
        self.assertEqual(_share_unit_factor(History(3.4e7), frame, SplitHistory(), 6.88e8), 6.88e8 / 3.4e7)
        self.assertEqual(_share_unit_factor(History(6.5e8), frame, SplitHistory(), 6.88e8), 1.0)
        self.assertEqual(_share_unit_factor(None, frame, SplitHistory(), 6.88e8), 1.0)


class LiquidityFloorTests(unittest.TestCase):
    """Names below the dollar-volume floor are not research candidates."""

    def _universe(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        thin = histories["T00"].copy()
        thin["Volume"] = 20.0          # about $200 a day at these prices
        histories["T00"] = thin
        return universe, histories, benchmarks

    def test_thinly_traded_observations_are_dropped_by_default(self):
        universe, histories, benchmarks = self._universe()
        analysis = build_backtest(universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG)
        frame = analysis["_observations"]

        self.assertNotIn("T00", set(frame["ticker"]))
        self.assertTrue((frame["average_dollar_volume_30d"] >= 250_000).all())
        self.assertGreater(analysis["universe_band"]["below_liquidity_floor"], 0)
        self.assertEqual(analysis["minimum_average_dollar_volume"], 250_000)

    def test_a_zero_floor_is_the_control(self):
        universe, histories, benchmarks = self._universe()
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "minimum_average_dollar_volume": 0},
        )
        self.assertIn("T00", set(analysis["_observations"]["ticker"]))
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
        self.assertIn("_no_liquidity_floor", paths["backtest_json_path"])


class SizeBandTests(unittest.TestCase):
    """Bigger bands replay the same rows with a different market-cap window."""

    def test_large_band_keeps_only_the_months_a_name_was_large(self):
        from src.backtest import SIZE_BANDS

        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        grower = histories["T24"].copy()
        grower["Close"] = np.linspace(1.0, 30.0, len(grower))
        histories["T24"] = grower
        # Worth 30B at the end of its series: large for its last two thirds.
        universe[24] = {**universe[24], "market_cap": 3e10, "source_status": "FILTERED"}
        analysis = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "point_in_time_universe": True, "size_band": "large",
                    "minimum_cross_section": 2},
        )
        frame = analysis["_observations"]
        self.assertEqual(set(frame["ticker"]), {"T24"})
        self.assertTrue((frame["universe_market_cap"] >= SIZE_BANDS["large"][0]).all())
        self.assertEqual(analysis["size_band"], "large")
        self.assertEqual(analysis["market_cap_band"], {"minimum": 1e10, "maximum": None})
        with tempfile.TemporaryDirectory() as directory:
            paths = export_backtest(analysis, Path(directory))
        self.assertTrue(paths["backtest_json_path"].endswith("backtest_RUN1_large.json"))

    def test_as_of_scores_one_date_with_the_replay_code(self):
        universe, histories, benchmarks = _synthetic_universe(ticker_count=25)
        full = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1", config=CONFIG,
        )["_observations"]
        month_end = full[full["period"] == sorted(set(full["period"]))[-3]]
        target = pd.Timestamp(month_end["date"].iloc[0])
        single = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "as_of": target.date().isoformat()},
        )["_observations"]
        self.assertEqual(set(single["date"]), {target.date().isoformat()})
        merged = month_end.set_index("ticker").join(
            single.set_index("ticker"), rsuffix="_as_of",
        )
        for column in ("score_v2", "v2_momentum_long", "excess_1M"):
            self.assertTrue(np.allclose(merged[column], merged[f"{column}_as_of"]), column)
        # Saturday after a Friday session still scores that Friday.
        friday = [day for day in _calendar(700)[600:650] if day.dayofweek == 4][0]
        weekend = build_backtest(
            universe, histories, benchmarks, {"US": "SPY"}, "RUN1",
            config={**CONFIG, "as_of": (friday + pd.Timedelta(days=1)).date().isoformat()},
        )["_observations"]
        self.assertEqual(set(weekend["date"]), {friday.date().isoformat()})

    def test_band_config_is_validated(self):
        from src.backtest import _validated_config, market_cap_band

        self.assertEqual(_validated_config(None)["size_band"], "small")
        self.assertEqual(market_cap_band(_validated_config({"size_band": "mid"})), (1e9, 1e10))
        self.assertEqual(market_cap_band(_validated_config({"size_band": "large"}))[1], float("inf"))
        with self.assertRaises(ValueError):
            _validated_config({"size_band": "huge"})
        with self.assertRaises(ValueError):
            _validated_config({"size_band": "mid", "point_in_time_universe": False})
