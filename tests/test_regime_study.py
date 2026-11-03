"""The regime study labels month-ends with the live rules and groups ICs by them."""

import unittest

import pandas as pd

from src import regime_study as rs


def _history(values, start="2019-01-01"):
    dates = pd.bdate_range(start=start, periods=len(values))
    return pd.DataFrame({"Date": dates, "Close": values})


class RegimeStudyTests(unittest.TestCase):
    def setUp(self):
        # 300 rising sessions, then a 30% fall over 60 sessions.
        rising = [100.0 + 0.2 * i for i in range(300)]
        falling = [rising[-1] * (1 - 0.005 * i) for i in range(1, 61)]
        prices = rising + falling
        self.histories = {
            "SPY": _history(prices), "IWM": _history(prices),
            "^VIX": _history([30.0] * 300 + [40.0] * 60),
        }
        sessions = pd.bdate_range(start="2019-01-01", periods=len(prices))
        self.periods = sorted({f"{d.year}-{d.month:02d}" for d in sessions[220:]})

    def test_month_ends_get_the_live_labels(self):
        labels = rs.label_periods(self.periods, self.histories).set_index("period")
        self.assertEqual(labels.loc[self.periods[0], "us"], "uptrend")
        self.assertEqual(labels.loc[self.periods[-1], "us"], "bear")
        self.assertEqual(labels.loc[self.periods[0], "volatility"], "high")

    def test_ics_group_by_state_and_by_what_the_market_did_next(self):
        rows = []
        for index, period in enumerate(self.periods):
            fell = index % 2 == 0
            rows.append({"period": period, "horizon": "1M", "ic_score_v3": 0.2 if fell else 0.0,
                         "mean_benchmark_return": -3.0 if fell else 2.0})
        result = rs.study(pd.DataFrame(rows), self.histories, composites=("score_v3", "absent"))
        stats = result["horizons"]["1M"]["score_v3"]
        self.assertEqual(stats["by_market_next"]["market_fell"]["mean_ic"], 0.2)
        self.assertEqual(stats["by_market_next"]["market_rose"]["mean_ic"], 0.0)
        self.assertLess(stats["ic_vs_benchmark_return_rank_correlation"], -0.9)
        self.assertIn("uptrend", stats["by_state_at_formation"]["us"])
        self.assertNotIn("absent", result["horizons"]["1M"])
        self.assertIn("# Market regime study", rs.render_markdown(result, "RUN"))

    def test_episodes_count_separate_runs(self):
        self.assertEqual(rs.episodes(pd.Series(["up", "up", "bear", "up", None, "bear"])),
                         {"up": 2, "bear": 2})


if __name__ == "__main__":
    unittest.main()
