"""The scorecard counts cohorts by each rule, pools them, and applies the rule."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from src import scorecard as sc


NOW = datetime(2028, 6, 1, tzinfo=timezone.utc)


def _months(count, start=(2026, 11)):
    year, month = start
    for _ in range(count):
        yield year, month
        month += 1
        if month == 13:
            year, month = year + 1, 1


def _cohort(kind, year, month, day=16, horizons=None, frozen_lag_days=0, resolution=None, run=None,
            model_version="test"):
    anchor = datetime(year, month, day, 22, tzinfo=timezone.utc)
    baseline = {
        "run_id": run or f"{year}{month:02d}{day:02d}T220000Z-{kind[:4]:0<8}"[:26],
        "baseline_id": f"id-{kind}-{year}-{month}-{day}",
        "baseline_as_of": anchor.isoformat(),
        "frozen_at": (anchor + timedelta(days=frozen_lag_days)).isoformat(),
        "model_version": model_version,
        "candidates": [{"horizons": {
            label: {"eligible_at": (anchor + timedelta(days=days)).isoformat()}
            for label, days in {"1M": 30, "3M": 91, "6M": 182, "1Y": 365}.items()
        }}],
    }
    if resolution is not None and horizons is not None:
        resolution = {"baseline_id": baseline["baseline_id"], "eligible_horizons": list(horizons),
                      "horizons": {label: resolution.get(label, {}) for label in horizons},
                      **{k: v for k, v in resolution.items() if k not in sc.HORIZONS}}
    return sc.cohort_record(kind, baseline, resolution)


def _research(year, month, defensive_ic=0.05, v3_ic=0.02, spread=1.0, **extra):
    block = {
        "screen_comparison": {
            "resolved": 400,
            "information_coefficient": {"score_defensive": defensive_ic, "score_v3": v3_ic},
            "defensive_minus_v3_information_coefficient": round(defensive_ic - v3_ic, 4),
            "most_minus_least_defensive_median_percent": spread,
        },
        "bank_lane_comparison": {
            "passes_bank_lane": {"resolved": 50, "median_excess_percent": 1.0},
            "bank_dearer_half": {"resolved": 50, "median_excess_percent": -1.0},
            "cheaper_minus_dearer_median_percent": 2.0,
            "bank_lane_minus_v3_lane_median_percent": 0.5,
        },
    }
    return _cohort("research", year, month, horizons=("1M", "3M", "6M"),
                   resolution={"1M": block, "3M": block, "6M": block, **extra})


def _test(name):
    return next(test for test in sc.TESTS if test["name"] == name)


def _judged(cohorts, name):
    return next(test for test in sc.build_scorecard(cohorts, NOW)["tests"] if test["name"] == name)


class CountingTests(unittest.TestCase):
    def test_cohorts_before_november_and_repeats_in_a_month_are_not_counted(self):
        cohorts = [
            _cohort("research", 2026, 10, 20),
            _cohort("research", 2026, 11, 16),
            _cohort("research", 2026, 11, 28),
            _cohort("research", 2026, 12, 16),
            _cohort("large_cap", 2026, 11, 16),
        ]
        counted, excluded = sc.counted_cohorts(cohorts, _test("defensive"))
        self.assertEqual([c["month"] for c in counted], ["2026-11", "2026-12"])
        self.assertEqual(
            sorted(c["excluded_because"] for c in excluded),
            ["a second cohort in the same month", "frozen before the test started"],
        )

    def test_large_caps_count_only_the_window_and_prompt_freezes(self):
        cohorts = [_cohort("large_cap", year, month) for year, month in _months(13)]
        cohorts.append(_cohort("large_cap", 2026, 10, 20, frozen_lag_days=15))
        cohorts[2] = _cohort("large_cap", 2027, 1, frozen_lag_days=8)
        counted, excluded = sc.counted_cohorts(cohorts, _test("large_cap"))
        self.assertEqual(len(counted), 11)
        reasons = sorted(c["excluded_because"] for c in excluded)
        self.assertEqual(reasons, [
            "after the counted window",
            "frozen before the test started",
            "frozen more than 7 days after its run",
        ])

    def test_only_the_first_twelve_count(self):
        cohorts = [_cohort("research", year, month) for year, month in _months(14)]
        counted, excluded = sc.counted_cohorts(cohorts, _test("defensive"))
        self.assertEqual(len(counted), 12)
        self.assertEqual(counted[-1]["month"], "2027-10")
        self.assertEqual({c["excluded_because"] for c in excluded}, {"after the first 12 cohorts"})


class PoolTests(unittest.TestCase):
    def test_mean_count_and_newey_west_t_need_enough_cohorts(self):
        few = sc.pool([0.1, 0.2, None, -0.1], "6M")
        self.assertEqual(few["observations"], 3)
        self.assertEqual(few["positive"], 2)
        self.assertAlmostEqual(few["mean"], 0.0667, places=4)
        self.assertIsNone(few["newey_west_t"])  # 5 lags need 8 cohorts
        many = sc.pool([0.05, 0.06, 0.04, 0.07, 0.05, 0.06, 0.05, 0.04], "6M")
        self.assertGreater(many["newey_west_t"], 2)


class VerdictTests(unittest.TestCase):
    def test_eleven_resolved_cohorts_decide_nothing(self):
        cohorts = [_research(year, month) for year, month in _months(11)]
        test = _judged(cohorts, "defensive")
        self.assertEqual(test["status"], "watching")
        self.assertIsNone(test["verdict"])
        self.assertTrue(test["provisional"])
        self.assertEqual(test["cohorts_resolved_at_primary"], 11)

    def test_twelve_good_cohorts_adopt_defensive_and_keep_the_bank_lane(self):
        values = [0.04, 0.06, 0.05, 0.07, 0.03, 0.05, 0.06, 0.04, 0.05, 0.06, 0.05, 0.04]
        cohorts = [
            _research(year, month, defensive_ic=value)
            for (year, month), value in zip(_months(12), values)
        ]
        defensive = _judged(cohorts, "defensive")
        self.assertEqual(defensive["status"], "decided")
        self.assertEqual(defensive["verdict"], "adopt defensive-v1 as the screen's sort")
        self.assertTrue(all(item["met"] for item in defensive["criteria"]))
        self.assertEqual(_judged(cohorts, "bank_lane")["verdict"], "keep the bank lane")
        self.assertEqual(defensive["decision_due"], "2028-04-15")

    def test_a_negative_mean_ic_retires_defensive(self):
        cohorts = [_research(year, month, defensive_ic=-0.03, spread=-1.0) for year, month in _months(12)]
        self.assertEqual(_judged(cohorts, "defensive")["verdict"], "retire: mean IC is negative")

    def test_a_positive_but_insignificant_ic_is_inconclusive(self):
        values = [0.2, -0.18, 0.21, -0.19, 0.2, -0.18, 0.22, -0.2, 0.19, -0.18, 0.2, -0.17]
        cohorts = [
            _research(year, month, defensive_ic=value, v3_ic=-0.5)
            for (year, month), value in zip(_months(12), values)
        ]
        test = _judged(cohorts, "defensive")
        self.assertEqual(test["verdict"], "inconclusive: not adopted, not retired")
        self.assertFalse(test["criteria"][0]["met"])


class AiReviewTests(unittest.TestCase):
    def _review(self, year, month, spread, avoid=5, dry_run=False):
        comparison = {"dry_run": dry_run, "checklist_version": "review-v1", "horizons": {
            "6M": {"resolved": 50, "rest_minus_avoid_median_percent": spread, "by_verdict": {
                "clear": {"resolved": 0}, "caution": {"resolved": 50 - avoid}, "avoid": {"resolved": avoid},
            }},
        }}
        return _cohort("research", year, month, horizons=("6M",),
                       resolution={"6M": {}, "ai_review_comparison": comparison})

    def test_dry_runs_add_nothing_and_cohorts_without_avoid_add_no_spread(self):
        months = list(_months(3))
        cohorts = [
            self._review(*months[0], 2.0),
            self._review(*months[1], None, avoid=0),
            self._review(*months[2], 5.0, dry_run=True),
        ]
        test = _judged(cohorts, "ai_review")
        block = test["horizons"]["6M"]
        self.assertEqual(block["cohorts_resolved"], 3)
        self.assertEqual(block["pooled"]["rest_minus_avoid_median"]["observations"], 1)
        self.assertEqual(block["pooled"]["rest_minus_avoid_median"]["mean"], 2.0)
        self.assertIsNone(block["cohorts"][2]["observation"])
        self.assertEqual(block["cohorts"][1]["observation"]["avoid"], 0)


class LargeCapTests(unittest.TestCase):
    def _resolution(self):
        candidates = []
        for index in range(100):
            top = index < 25
            excess = 30.0 - index * 0.5 if top else float(index % 20) - 10.0
            if index == 0:
                horizon = {"status": "unresolved_stale"}
            else:
                horizon = {"status": "resolved", "excess_return_percent": excess, "benchmark_return_percent": 4.0}
            candidates.append({
                "ticker": f"T{index:03d}",
                "classification": "improvement_top_25" if top else "improvement_quintile_3",
                # v3 likes the last names, which did middling.
                "scores": {"score_improvement": 100 - index, "score_v3": float(index)},
                "horizons": {"6M": horizon},
            })
        return {"6M": {"model_comparison": {
            "score_improvement": {"information_coefficient": 0.4},
            "score_v3": {"information_coefficient": -0.1},
        }}, "candidates": candidates}

    def test_top_25_return_winner_share_and_v3_comparison(self):
        cohort = _cohort("large_cap", 2026, 11, horizons=("6M",), resolution=self._resolution())
        observation = sc.large_cap_observation(cohort, "6M")
        self.assertEqual(observation["names"], 99)
        self.assertEqual(observation["top_25_resolved"], 24)
        self.assertEqual(observation["top_25_unresolved"], 1)
        # Names 1..24 have excess 29.5 down to 18.0, all above every other name.
        self.assertAlmostEqual(observation["top_25_mean_excess"], 23.75)
        # The band's top 10% is 9 names (99 // 10), all inside the top 25.
        self.assertAlmostEqual(observation["top_25_winner_share"], round(100 * 9 / 24, 2))
        self.assertEqual(observation["spy_return"], 4.0)
        self.assertEqual(observation["band_ic"], 0.4)
        self.assertEqual(observation["v3_top_25_winner_share"], 0.0)
        self.assertLess(observation["v3_top_25_mean_excess"], 10)

    def test_twelve_cohorts_that_beat_spy_pass(self):
        cohorts = []
        for year, month in _months(12):
            resolution = self._resolution()
            resolution["6M"]["model_comparison"]["score_improvement"]["information_coefficient"] = (
                0.3 + 0.01 * month
            )
            cohorts.append(_cohort("large_cap", year, month, horizons=("6M",), resolution=resolution))
        test = _judged(cohorts, "large_cap")
        self.assertEqual(test["status"], "decided")
        self.assertTrue(test["verdict"].startswith("pass"))


def _v3_resolution(seed=0, spy=3.0, noise=1.0):
    """Ranked names whose outcomes follow v3, plus names outside the screen."""
    import random

    rng = random.Random(seed)
    candidates = []

    def add(ticker, status, v3, challenger, excess):
        scores = {}
        if v3 is not None:
            scores["score_v3"] = v3
        if challenger is not None:
            scores["score_v3_challenger"] = challenger
        candidates.append({
            "ticker": ticker, "screen_status": status, "benchmark": "SPY", "scores": scores,
            "horizons": {"6M": {"status": "resolved", "excess_return_percent": excess,
                                "benchmark_return_percent": spy}},
        })

    for index in range(100):
        v3 = float(index)
        excess = index * 0.2 - 10 + rng.gauss(0, noise * 4)
        add(f"R{index:03d}", "passes" if index >= 40 else "low_v3_quintile",
            v3, v3 + rng.gauss(0, 60), excess)
    for index in range(20):
        add(f"X{index:03d}", "rejected_by_filters", None, None, -15.0 + index * 0.1)
    for index in range(10):
        # Illiquid names may carry a score; they are outside the screen test.
        add(f"I{index:03d}", "below_liquidity_floor", float(index), None, 500.0)
    return {"6M": {}, "candidates": candidates}


class V3ScreenTests(unittest.TestCase):
    def _cohort(self, year, month, **kwargs):
        return _cohort("research", year, month, horizons=("6M",), resolution=_v3_resolution(**kwargs),
                       model_version=sc.V3_VERSION)

    def test_observation_uses_ranked_names_and_screen_groups_only(self):
        observation = sc.v3_observation(self._cohort(2026, 11, noise=0.0), "6M")
        self.assertEqual(observation["names"], 100)
        self.assertEqual(observation["v3_ic"], 1.0)
        self.assertEqual(observation["passes"], 60)
        self.assertEqual(observation["rejected"], 60)
        self.assertGreater(observation["passes_minus_rejected_median"], 5)
        self.assertLess(observation["challenger_minus_v3_ic"], 0)
        self.assertEqual(observation["v3_ic_same_names"], 1.0)
        self.assertEqual(observation["spy_return"], 3.0)

    def test_another_v3_version_is_not_counted(self):
        cohorts = [
            _cohort("research", 2026, 11, model_version="v3.0-shadow-composite"),
            _cohort("research", 2026, 12, model_version=sc.V3_VERSION),
        ]
        counted, excluded = sc.counted_cohorts(cohorts, _test("v3_screen"))
        self.assertEqual([c["month"] for c in counted], ["2026-12"])
        self.assertEqual(excluded[0]["excluded_because"],
                         f"scored by v3.0-shadow-composite, not {sc.V3_VERSION}")

    def test_twelve_good_cohorts_keep_v3_and_the_challenger_does_not_replace_it(self):
        cohorts = [
            self._cohort(year, month, seed=month, spy=5.0 if month % 2 else -5.0)
            for year, month in _months(12)
        ]
        screen = _judged(cohorts, "v3_screen")
        self.assertEqual(screen["verdict"], "keep v3 as the screen")
        self.assertEqual(_judged(cohorts, "v3_challenger")["verdict"], "v3.2 stays")
        split = screen["horizons"]["6M"]["market_split"]
        self.assertEqual(split["spy_rose"]["observations"], 6)
        self.assertEqual(split["spy_fell"]["observations"], 6)
        text = sc.render_markdown(sc.build_scorecard(cohorts, NOW))
        self.assertIn("Reported only, mean v3 IC when SPY rose", text)


class FileTests(unittest.TestCase):
    def test_scorecard_reads_exports_and_ignores_a_resolution_of_another_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = "20261116T220000Z-abcdef01"
            cohort = _research(2026, 11)
            baseline = {
                "run_id": run, "baseline_id": "B1", "baseline_as_of": cohort["baseline_as_of"],
                "candidates": [{"horizons": {
                    label: {"eligible_at": moment} for label, moment in cohort["eligible_at"].items()
                }}],
            }
            (root / f"research_forward_baseline_{run}_v.json").write_text(json.dumps(baseline), "utf-8")
            resolution = {**cohort["resolution"], "baseline_id": "B1"}
            (root / f"baseline_resolution_research_{run}.json").write_text(json.dumps(resolution), "utf-8")
            other = "20261216T220000Z-abcdef02"
            (root / f"research_forward_baseline_{other}_v.json").write_text(
                json.dumps({**baseline, "run_id": other, "baseline_id": "B2",
                            "baseline_as_of": "2026-12-16T22:00:00+00:00"}), "utf-8")
            (root / f"baseline_resolution_research_{other}.json").write_text(json.dumps(resolution), "utf-8")

            written = sc.write_scorecard(root, NOW)
            defensive = next(t for t in written["card"]["tests"] if t["name"] == "defensive")
            self.assertEqual(defensive["cohorts_counted"], 2)
            self.assertEqual(defensive["cohorts_resolved_at_primary"], 1)
            self.assertEqual(defensive["next_result"]["run_id"], other)
            text = Path(written["markdown_path"]).read_text("utf-8")
            self.assertIn("# Forward-test scorecard", text)
            self.assertIn("| Defensive ordering inside the screen (defensive-v1) | 2 of 12 | 1 | watching |", text)
            self.assertIn("(provisional)", text)


if __name__ == "__main__":
    unittest.main()
