"""The large-cap cohort ranks one date's band by improvement-v1 and freezes it."""

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd

from src import large_cap_cohort as lc
from src.baseline_resolution import resolve_baseline


ANCHOR = "2026-11-16T22:00:00+00:00"


def _frame(names=60, seed=5):
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "period": ["2026-11-16"] * names,
        "date": ["2026-11-16"] * names,
        "ticker": [f"L{index:02d}" for index in range(names)],
        "country": ["US"] * names,
        "sector": ["Technology"] * names,
        "pit_revenue_growth_ttm": np.linspace(-0.2, 0.6, names),
        "pit_revenue_acceleration": np.linspace(-0.1, 0.1, names),
        "pit_gross_margin_change": np.linspace(-0.05, 0.05, names),
        "v2_momentum_long": np.linspace(-0.3, 0.9, names),
        "score_v3": rng.uniform(20, 80, names),
        "score_v3_excluded": [False] * names,
        "universe_market_cap": np.linspace(1.1e10, 3e12, names),
        "average_dollar_volume_30d": [5e8] * names,
    })


class CandidateRowTests(unittest.TestCase):
    def test_only_size_filtered_rows_above_the_margin_are_priced(self):
        results = [
            {"ticker": "A", "status": "FILTERED", "reason_flags": "Above maximum market cap", "market_cap": 2e10},
            {"ticker": "B", "status": "FILTERED", "reason_flags": "Above maximum market cap", "market_cap": 2e9},
            {"ticker": "C", "status": "FILTERED", "reason_flags": "Unsupported asset type", "market_cap": 5e10},
            {"ticker": "D", "status": "OK", "market_cap": 5e8},
        ]
        self.assertEqual([row["ticker"] for row in lc.candidate_rows(results)], ["A"])


class BaselineTests(unittest.TestCase):
    def setUp(self):
        results = [{"ticker": f"L{index:02d}", "company_name": f"Large {index}"} for index in range(60)]
        self.baseline = lc.build_large_cap_baseline(
            _frame(), results, "RUN1", ANCHOR, frozen_at="2026-11-16T23:00:00+00:00",
        )

    def test_the_most_improved_names_are_the_top_25(self):
        top = lc.top_names(self.baseline)
        self.assertEqual(len(top), 25)
        # Every input rises with the index, so the last names score highest.
        self.assertEqual(top[0]["ticker"], "L59")
        self.assertEqual(top[0]["improvement_rank"], 1)
        self.assertEqual(top[0]["company_name"], "Large 59")
        counts = self.baseline["cohort_counts"]
        self.assertEqual(counts["improvement_top_25"], 25)
        self.assertEqual(sum(counts.values()), 60)
        self.assertIn("improvement_quintile_1", counts)
        self.assertEqual(self.baseline["kind"], "large_cap")
        self.assertEqual(self.baseline["compared_scores"], ["score_improvement", "score_v3"])
        self.assertEqual(sorted(top[0]["horizons"]), ["1M", "1Y", "3M", "6M"])
        self.assertTrue(top[0]["horizons"]["1M"]["eligible_at"].startswith("2026-12-16"))

    def test_an_empty_band_is_an_error(self):
        with self.assertRaises(ValueError):
            lc.build_large_cap_baseline(_frame().iloc[0:0], [], "RUN1", ANCHOR)

    def test_export_is_immutable_and_lists_the_top_25(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = lc.export_large_cap_baseline(self.baseline, Path(directory))
            self.assertTrue(paths["large_cap_baseline_json_path"].endswith(
                "large_cap_forward_baseline_RUN1_large-cap-v1.json"))
            report = Path(paths["large_cap_cohort_markdown_path"]).read_text("utf-8")
            self.assertIn("| 1 | L59 | Large 59 |", report)
            self.assertEqual(lc.existing_baseline(Path(directory), "RUN1").name,
                             "large_cap_forward_baseline_RUN1_large-cap-v1.json")
            with self.assertRaises(FileExistsError):
                lc.export_large_cap_baseline(self.baseline, Path(directory))

    def test_resolver_uses_the_cohorts_and_scores_the_baseline_declares(self):
        baseline = json.loads(json.dumps(self.baseline))
        days = pd.bdate_range("2026-11-10", "2026-12-31")
        series = {
            "SPY": [{"date": day.date().isoformat(), "close": 100.0} for day in days],
        }
        for row in baseline["candidates"]:
            # Better-ranked names rise more.
            gain = (61 - (row["improvement_rank"] or 61)) / 100
            series[row["ticker"]] = [
                {"date": day.date().isoformat(), "close": 10.0 * (1 + gain * (day >= pd.Timestamp("2026-12-01")))}
                for day in days
            ]
        resolution = resolve_baseline(baseline, series, as_of=date(2026, 12, 20))
        report = resolution["horizons"]["1M"]
        self.assertEqual(resolution["kind"], "large_cap")
        counts = baseline["cohort_counts"]
        self.assertEqual(
            report["selected"]["resolved"],
            counts["improvement_top_25"] + counts.get("improvement_quintile_5", 0),
        )
        self.assertEqual(report["control"]["resolved"], counts["improvement_quintile_1"])
        self.assertGreater(report["selected"]["median_excess_percent"], report["control"]["median_excess_percent"])
        self.assertIn("score_improvement", report["model_comparison"])
        self.assertGreater(report["model_comparison"]["score_improvement"]["information_coefficient"], 0.9)


if __name__ == "__main__":
    unittest.main()
