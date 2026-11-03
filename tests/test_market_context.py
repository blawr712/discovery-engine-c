"""Market context: snapshot figures, fixed regime labels, and where they're frozen."""

from datetime import date, datetime, timezone
import unittest

import numpy as np
import pandas as pd

import main
from src import market_context as mc
from src.monthly import STEP_ORDER, build_cycle_report
from src.research_baseline import build_research_baseline


def _history(closes, end="2026-10-19"):
    dates = pd.bdate_range(end=end, periods=len(closes))
    return pd.DataFrame({"Date": dates, "Close": closes, "Volume": 1_000_000})


def _rising(n=300, start=100.0, step=0.1):
    return [start + step * index for index in range(n)]


def _histories(**overrides):
    histories = {symbol: _history(_rising()) for symbol in mc.symbols()}
    histories["^VIX"] = _history([18.0] * 300)
    histories["^TNX"] = _history([4.5] * 300)
    histories["^IRX"] = _history([4.0] * 300)
    histories.update(overrides)
    return histories


ANCHOR = datetime(2026, 10, 20, 0, 55, tzinfo=timezone.utc)


class SessionTests(unittest.TestCase):
    def test_anchor_before_the_close_uses_the_previous_session(self):
        self.assertEqual(mc.last_session(datetime(2026, 10, 19, 18, 0, tzinfo=timezone.utc)), date(2026, 10, 18))
        self.assertEqual(mc.last_session(datetime(2026, 10, 19, 21, 30, tzinfo=timezone.utc)), date(2026, 10, 19))

    def test_closes_after_the_session_and_bad_values_are_dropped(self):
        history = _history([10.0, 0.0, np.nan, 12.0, 13.0], end="2026-10-21")
        closes = mc.closes_through(history, date(2026, 10, 20))
        self.assertEqual(list(closes), [10.0, 12.0])


class TrendTests(unittest.TestCase):
    def test_rising_series(self):
        stats = mc.trend(pd.Series(_rising(), index=pd.bdate_range(end="2026-10-19", periods=300)))
        self.assertTrue(stats["above_sma_200"])
        self.assertEqual(stats["drawdown_from_high_percent"], 0.0)
        self.assertAlmostEqual(stats["return_1M_percent"], (129.9 / 127.8 - 1) * 100, places=2)
        self.assertNotIn("return_12M_percent", mc.trend(pd.Series(_rising(200))))

    def test_short_series_has_no_moving_average(self):
        stats = mc.trend(pd.Series([1.0, 2.0, 1.5]))
        self.assertNotIn("above_sma_200", stats)
        self.assertIsNone(mc.market_regime(stats))

    def test_level_percentile(self):
        stats = mc.level(pd.Series([10.0, 20.0, 30.0, 15.0]))
        self.assertEqual(stats["value"], 15.0)
        self.assertEqual(stats["one_year_percentile"], 50.0)


class RegimeTests(unittest.TestCase):
    def test_market_regime_thresholds(self):
        base = {"available": True, "above_sma_200": True}
        self.assertEqual(mc.market_regime({**base, "drawdown_from_high_percent": 25.0}), "bear")
        self.assertEqual(mc.market_regime({**base, "drawdown_from_high_percent": 20.0}), "bear")
        self.assertEqual(mc.market_regime({**base, "drawdown_from_high_percent": 12.0}), "correction")
        self.assertEqual(mc.market_regime({**base, "drawdown_from_high_percent": 5.0}), "uptrend")
        self.assertEqual(mc.market_regime({**base, "above_sma_200": False,
                                           "drawdown_from_high_percent": 5.0}), "downtrend")
        self.assertIsNone(mc.market_regime({"available": False}))

    def test_volatility_thresholds(self):
        self.assertEqual(mc.volatility_regime({"available": True, "value": 14.9}), "low")
        self.assertEqual(mc.volatility_regime({"available": True, "value": 15.0}), "normal")
        self.assertEqual(mc.volatility_regime({"available": True, "value": 25.0}), "high")

    def test_size_leadership(self):
        self.assertEqual(mc.size_leadership({"return_6M_percent": 5}, {"return_6M_percent": 6}), "small_caps_leading")
        self.assertEqual(mc.size_leadership({"return_6M_percent": 5}, {"return_6M_percent": 4}), "large_caps_leading")
        self.assertIsNone(mc.size_leadership({}, {"return_6M_percent": 4}))


class BreadthTests(unittest.TestCase):
    def test_only_tradeable_ok_rows_count_and_the_screen_is_its_own_group(self):
        liquid = {"status": "OK", "average_dollar_volume_30d": 1e6}
        rows = [
            {**liquid, "ticker": "A", "country": "US", "v2_momentum_medium": 0.2, "v2_high_proximity": 0.95},
            {**liquid, "ticker": "B", "country": "US", "v2_momentum_medium": -0.1, "v2_high_proximity": 0.5},
            {**liquid, "ticker": "C", "country": "CA", "v2_momentum_medium": 0.1, "v2_high_proximity": 0.8},
            {"status": "OK", "ticker": "D", "country": "US", "average_dollar_volume_30d": 10.0,
             "v2_momentum_medium": 0.5, "v2_high_proximity": 1.0},
            {"status": "FAILED", "ticker": "E", "country": "US", "average_dollar_volume_30d": 1e6},
        ]
        result = mc.breadth(rows, {"A": "passes", "C": "passes_bank_lane", "B": "low_v3_quintile"})
        self.assertEqual(result["all"]["names"], 3)
        self.assertEqual(result["US"]["names"], 2)
        self.assertEqual(result["US"]["rising_6m_percent"], 50.0)
        self.assertEqual(result["US"]["near_high_percent"], 50.0)
        self.assertEqual(result["screen"]["names"], 2)
        self.assertEqual(result["screen"]["median_drawdown_from_high_percent"], 12.5)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_and_summary(self):
        falling = _rising(300, start=200.0, step=-0.25)   # 37% below its high
        snapshot = mc.build_snapshot(_histories(IWM=_history(falling)), ANCHOR, rows=[])
        self.assertEqual(snapshot["through_session"], "2026-10-19")
        self.assertEqual(snapshot["regime"]["us"], "uptrend")
        self.assertEqual(snapshot["regime"]["us_small"], "bear")
        self.assertEqual(snapshot["regime"]["volatility"], "normal")
        self.assertEqual(snapshot["regime"]["size_leadership"], "large_caps_leading")
        self.assertEqual(snapshot["yields"]["curve_10y_minus_3m"], 0.5)
        self.assertEqual(snapshot["missing_series"], [])
        self.assertEqual(len(snapshot["sectors"]), len(mc.SECTORS))
        summary = mc.summary(snapshot)
        self.assertEqual(summary["regime"], snapshot["regime"])
        line = mc.describe(summary)
        self.assertIn("U.S. uptrend", line)
        self.assertIn("U.S. small caps bear", line)
        self.assertIn("VIX 18.0 (normal)", line)
        self.assertIn("# Market context", mc.render_markdown(snapshot, "RUN"))

    def test_missing_series_leave_gaps_not_errors(self):
        histories = _histories(**{"^VIX": None, "XIU.TO": pd.DataFrame()})
        snapshot = mc.build_snapshot(histories, ANCHOR)
        self.assertEqual(snapshot["missing_series"], ["XIU.TO", "^VIX"])
        self.assertIsNone(snapshot["regime"]["canada"])
        self.assertIsNone(snapshot["regime"]["volatility"])
        self.assertIsNone(snapshot["breadth"])
        self.assertIn("Canada unknown", mc.describe(snapshot))
        self.assertEqual(mc.describe(None), "not recorded")


class WiringTests(unittest.TestCase):
    def test_snapshot_for_run_survives_a_failing_series(self):
        histories = _histories()

        class Source:
            def get_price_history(self, symbol, period):
                if symbol == "HYG":
                    raise RuntimeError("provider down")
                return histories[symbol]

        snapshot = main.market_snapshot_for_run(ANCHOR.isoformat(), [], [], source=Source())
        self.assertEqual(snapshot["missing_series"], ["HYG"])
        self.assertFalse(snapshot["credit"]["available"])

    def test_cohort_freezes_the_summary_outside_its_id(self):
        queue = [{"research_rank": index + 1, "ranking_basis": "score_v3", "ticker": f"T{index}",
                  "country": "US", "score_v3": 90.0 - index} for index in range(10)]
        config = {"top_n": 2, "quantiles": 5, "model_version": "v3-test", "horizon_days": {"1M": 30}}
        summary = mc.summary(mc.build_snapshot(_histories(), ANCHOR))
        with_market = build_research_baseline(queue, "RUN", ANCHOR.isoformat(), config, market_context=summary)
        without = build_research_baseline(queue, "RUN", ANCHOR.isoformat(), config)
        self.assertEqual(with_market["market_context"]["regime"]["us"], "uptrend")
        self.assertIsNone(without["market_context"])
        self.assertEqual(with_market["baseline_id"], without["baseline_id"])

    def test_cycle_report_shows_the_market_at_freeze_and_for_resolved_baselines(self):
        summary = mc.summary(mc.build_snapshot(_histories(), ANCHOR))
        steps = {name: {"status": "done"} for name in STEP_ORDER}
        steps["freeze"]["outputs"] = {"market": summary}
        state = {"cycle": "2026-11", "status": "completed", "run_id": "RUN", "warnings": [], "steps": steps}
        report = build_cycle_report(state, [{
            "run_id": "OLD", "kind": "research", "horizons": ["1M"],
            "summary": {"market_at_freeze": summary, "1M": {"selected": {}, "control": {}}},
        }])
        self.assertIn("## Market at freeze", report)
        self.assertIn("- research `OLD`: U.S. uptrend", report)
        self.assertNotIn("## Market at freeze", build_cycle_report({**state, "steps": {
            name: {"status": "done"} for name in STEP_ORDER}}))


if __name__ == "__main__":
    unittest.main()
