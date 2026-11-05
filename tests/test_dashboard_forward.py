"""The dashboard's forward-test scorecard and large-cap top 25."""

from datetime import date
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.request import urlopen

import pandas as pd

from src import large_cap_cohort as lc
from src.baseline_resolution import export_baseline_resolution, resolve_baseline
from src.dashboard import DashboardStore, create_dashboard_server
from src.scorecard import write_scorecard
from tests import test_dashboard_queue as queue_tests
from tests.test_large_cap_cohort import ANCHOR, _frame


RUN = "20261116T220000Z-abcdef01"


def _baseline():
    results = [{"ticker": f"L{index:02d}", "company_name": f"Large {index}"} for index in range(60)]
    frame = _frame()
    # One name ranked on momentum alone, as happens when fundamentals are missing.
    frame.loc[59, ["pit_revenue_growth_ttm", "pit_revenue_acceleration", "pit_gross_margin_change"]] = None
    return lc.build_large_cap_baseline(frame, results, RUN, ANCHOR, frozen_at="2026-11-16T23:00:00+00:00")


def _resolution(baseline):
    days = pd.bdate_range("2026-11-10", "2026-12-31")
    series = {"SPY": [{"date": day.date().isoformat(), "close": 100.0} for day in days]}
    for row in baseline["candidates"]:
        gain = (61 - (row["improvement_rank"] or 61)) / 100
        series[row["ticker"]] = [
            {"date": day.date().isoformat(), "close": 10.0 * (1 + gain * (day >= pd.Timestamp("2026-12-01")))}
            for day in days
        ]
    return resolve_baseline(baseline, series, as_of=date(2026, 12, 20))


class ForwardDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.database, self.exports, self.run_id = queue_tests.ResearchQueueAndEvidenceTests()._fixture(root)
        self.store = DashboardStore(self.database, root / "w.json", self.exports)

    def tearDown(self):
        self.temporary.cleanup()

    def test_missing_artifacts_say_how_to_make_them(self):
        self.assertIn("python main.py --scorecard", self.store.forward_tests()["message"])
        self.assertIn("--freeze-large-caps", self.store.large_caps()["message"])

    def test_top_25_with_inputs_outcomes_and_counting(self):
        baseline = _baseline()
        lc.export_large_cap_baseline(baseline, self.exports)
        pending = self.store.large_caps(RUN)
        self.assertEqual(len(pending["rows"]), 25)
        self.assertEqual(pending["rows"][0]["outcomes"]["1M"]["status"], "pending")
        self.assertEqual(pending["eligible_at"]["1M"], "2026-12-16")
        self.assertFalse(pending["counting"]["known"])

        export_baseline_resolution(_resolution(baseline), self.exports)
        write_scorecard(self.exports)
        data = self.store.large_caps(RUN)
        self.assertTrue(data["counting"]["counted"])
        self.assertEqual(data["horizons"], ["1M"])
        top = data["rows"][0]
        self.assertEqual(top["ticker"], "L59")
        self.assertEqual(top["inputs_present"], 1)
        self.assertGreater(top["outcomes"]["1M"]["excess_return_percent"], 50)
        self.assertGreater(data["summary"]["1M"]["top_25_mean_excess"], 0)
        # Any snapshot without a cohort falls back to the newest one.
        fallback = self.store.large_caps(self.run_id)
        self.assertEqual(fallback["run_id"], RUN)
        self.assertEqual(fallback["fallback_from_run_id"], self.run_id)

        card = self.store.forward_tests()
        self.assertTrue(card["available"])
        self.assertIn("band_ic", card["rank_correlations"])
        self.assertIn("top_25_mean_excess", card["labels"])
        large = next(test for test in card["tests"] if test["name"] == "large_cap")
        self.assertEqual(large["counted_runs"], [RUN])

    def test_http_routes_and_page_sections(self):
        lc.export_large_cap_baseline(_baseline(), self.exports)
        write_scorecard(self.exports)
        server = create_dashboard_server(
            self.database, port=0, watchlist_path=Path(self.temporary.name) / "w.json",
            moonshot_directory=self.exports,
        )
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            card = json.loads(urlopen(f"{base}/api/forward-tests").read())
            self.assertEqual(len(card["tests"]), 6)
            caps = json.loads(urlopen(f"{base}/api/large-caps?run_id={RUN}").read())
            self.assertEqual(caps["run_id"], RUN)
            html = urlopen(f"{base}/").read().decode("utf-8")
            for marker in ('id="forward"', 'id="large-caps"', "loadForward", "loadLargeCaps"):
                self.assertIn(marker, html)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
