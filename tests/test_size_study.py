"""The size study applies the pre-registered rule to a band's observations."""

import unittest

import numpy as np
import pandas as pd

from src import size_study as ss


def _observations(signal_strength=1.0, months=60, names=80, seed=3):
    """Synthetic months where a hidden quality drives 1Y excess returns."""
    rng = np.random.default_rng(seed)
    rows = []
    periods = pd.period_range("2017-01", periods=months, freq="M").astype(str)
    for period in periods:
        quality = rng.normal(size=names)
        noise = rng.normal(size=names)
        excess = 20 * signal_strength * quality + 20 * noise
        for index in range(names):
            rows.append({
                "period": period, "ticker": f"T{index}", "country": "US",
                "excess_1Y": excess[index], "excess_6M": excess[index] / 2, "excess_3M": excess[index] / 4,
                "score_v3": quality[index] + rng.normal(scale=0.5),
                "pit_revenue_growth_ttm": quality[index] + rng.normal(scale=0.5),
                "pit_revenue_acceleration": rng.normal(),
                "pit_gross_margin_change": rng.normal(),
                "v2_momentum_long": rng.normal(),
                "v2_volatility": rng.normal(),
            })
    return pd.DataFrame(rows)


class ImprovementScoreTests(unittest.TestCase):
    def test_equal_weight_percentiles_skip_missing_inputs(self):
        frame = pd.DataFrame({
            "period": ["A"] * 4,
            "pit_revenue_growth_ttm": [1, 2, 3, 4],
            "pit_revenue_acceleration": [4, 3, 2, 1],
            "pit_gross_margin_change": [1, 2, 3, np.nan],
            "v2_momentum_long": [np.nan] * 4,
        })
        scores = ss.improvement_score(frame)
        self.assertAlmostEqual(scores.iloc[0], (25 + 100 + 100 / 3) / 3)
        self.assertAlmostEqual(scores.iloc[3], (100 + 25) / 2)


class StudyTests(unittest.TestCase):
    def test_a_real_signal_passes_and_noise_does_not(self):
        result = ss.size_study(_observations(), "large", split="2019-07")
        v3 = result["candidates"]["score_v3"]
        self.assertEqual(v3["significance"]["1Y"]["classification"], "separates")
        self.assertTrue(v3["rule"]["passes"])
        fit = v3["outcomes"]["fit"]
        self.assertGreater(fit["median_excess_percent"][-1], fit["median_excess_percent"][0])
        self.assertGreater(fit["winner_share_percent"][-1], 10)
        self.assertEqual(result["forward_candidate"], "score_v3")
        self.assertEqual(result["signals"]["v2_volatility"]["1Y"]["classification"], "no")
        self.assertIn("# Size study (large caps)", ss.render_markdown(result, "RUN"))

    def test_nothing_passes_when_returns_are_noise(self):
        result = ss.size_study(_observations(signal_strength=0.0), "mid", split="2019-07")
        self.assertIsNone(result["forward_candidate"])
        self.assertFalse(result["candidates"]["score_v3"]["rule"]["passes"])

    def test_observation_paths_follow_the_backtest_names(self):
        self.assertEqual(ss.observations_path("x", "RUN", "mid").name, "backtest_observations_RUN_mid.csv.gz")
        self.assertEqual(ss.observations_path("x", "RUN", "small").name, "backtest_observations_RUN.csv.gz")


if __name__ == "__main__":
    unittest.main()
