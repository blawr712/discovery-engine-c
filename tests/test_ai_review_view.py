"""The dashboard's AI review tab: frozen and not-yet-frozen reviews, read only."""

import json
from pathlib import Path
from threading import Thread
import unittest
from urllib.request import urlopen

from src.ai_review_freeze import freeze_reviews
from src.ai_review_view import load_review_set, name_view, readable, review_runs, signature, summary_view
from src.dashboard import DashboardStore, create_dashboard_server
from src.history import index_saved_run
from tests import test_ai_review_freeze as prepared
from tests.test_ai_review_freeze import ANCHOR, good_review
from tests.test_dashboard_queue import ROWS, _save_run


def _listing(root: Path) -> dict[str, int]:
    return {str(path.relative_to(root)): path.stat().st_mtime_ns for path in root.rglob("*") if path.is_file()}


class ReviewViewTests(unittest.TestCase):
    """Reuses the prepared run from the freeze tests: UTMD, then DR.TO."""

    setUp = prepared.FreezeTests.setUp
    tearDown = prepared.FreezeTests.tearDown
    write = prepared.FreezeTests.write

    def review(self, **changes):
        review = good_review()
        review["data_check"][0]["agrees"] = False
        review["peer_comparison"]["text"] = "pit_earnings_yield is above the median."
        review.update(changes)
        self.write(self.run / "UTMD" / "review.json", review)

    def test_a_set_not_frozen_is_read_and_labelled_without_writing(self):
        self.review()
        before = _listing(self.root)
        review_set = load_review_set(self.exports, self.root / "ai_review", "RUN")
        self.assertEqual(_listing(self.root), before)
        self.assertFalse(review_set["frozen"])
        view = summary_view(review_set)
        self.assertIn("Not frozen", view["status_note"])
        self.assertEqual(view["checklist_version"], "review-v1")
        self.assertEqual(view["models"], ["claude-test"])
        self.assertEqual([name["ticker"] for name in view["names"]], ["UTMD", "DR.TO"])
        self.assertEqual(view["counts"]["caution"], 1)
        self.assertEqual(view["counts"]["not_reviewed"], 1)
        self.assertEqual(view["names"][0]["severity"], {"serious": 0, "concern": 1, "info": 0})
        self.assertEqual(view["data_problems"][0]["field"], "pit_revenue_ttm")
        self.assertEqual(view["data_problems"][0]["rows"][0]["gap_percent"], -0.2)
        self.assertEqual(view["outcomes"], [])

        detail = name_view(review_set, "utmd")
        self.assertEqual(detail["next"], "DR.TO")
        self.assertEqual(detail["findings"][0]["source"]["form"], "10-K")
        self.assertEqual(detail["findings"][0]["quote"], "We have no  debt.")
        self.assertEqual(detail["peer_comparison"]["text"], "earnings yield is above the median.")
        self.assertEqual(detail["peer_comparison"]["label"], "Discount partly explained")
        self.assertEqual(detail["peers"]["status"], "ok")
        self.assertIsNone(name_view(review_set, "NOPE"))

    def test_a_missing_review_is_awaiting_and_an_invalid_one_failed(self):
        view = summary_view(load_review_set(self.exports, self.root / "ai_review", "RUN"))
        self.assertEqual(view["names"][0]["state"], "awaiting")
        self.review(verdict="buy")
        view = summary_view(load_review_set(self.exports, self.root / "ai_review", "RUN"))
        self.assertEqual(view["names"][0]["state"], "failed")
        self.assertEqual(view["counts"]["failed"], 1)

    def test_freezing_switches_to_the_artifact(self):
        self.review()
        unfrozen = signature(self.exports, self.root / "ai_review", "RUN")
        freeze_reviews(self.run, self.exports, clock=lambda: ANCHOR)
        self.assertNotEqual(signature(self.exports, self.root / "ai_review", "RUN"), unfrozen)
        review_set = load_review_set(self.exports, self.root / "ai_review", "RUN")
        self.assertTrue(review_set["frozen"])
        self.assertIn("Frozen", summary_view(review_set)["status_note"])
        self.assertEqual(name_view(review_set, "UTMD")["peers"]["status"], "ok")
        self.assertEqual(review_runs(self.exports, self.root / "ai_review"), ["RUN"])

    def test_dashboard_tab_and_screen_chips(self):
        self.review()
        store = DashboardStore(self.root / "history.sqlite3", self.root / "w.json", self.exports,
                               ai_review_directory=self.root / "ai_review")
        tab = store.ai_review("RUN")
        self.assertTrue(tab["available"])
        self.assertIsNone(tab["fallback_note"])
        self.assertFalse(tab["frozen"])
        # A snapshot without reviews shows the newest reviewed run, and says so.
        other = store.ai_review("OTHER")
        self.assertEqual(other["run_id"], "RUN")
        self.assertIn("newest", other["fallback_note"])
        self.assertEqual(store.ai_review_name("UTMD", "RUN")["verdict"], "caution")
        self.assertFalse(store.ai_review_name("ZZZ", "RUN")["available"])
        chips = store._ai_reviews("RUN")
        self.assertFalse(chips["frozen"])
        self.assertEqual(set(chips["by_ticker"]), {"UTMD", "DR.TO"})

        index_saved_run(self.root / "history.sqlite3", self.root / "runs", _save_run(self.root / "runs", ROWS))
        server = create_dashboard_server(self.root / "history.sqlite3", port=0, moonshot_directory=self.exports,
                                         ai_review_directory=self.root / "ai_review")
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            listing = json.loads(urlopen(f"{base}/api/ai-review?run_id=RUN").read())
            self.assertEqual(listing["names"][0]["ticker"], "UTMD")
            detail = json.loads(urlopen(f"{base}/api/ai-review/DR.TO?run_id=RUN").read())
            self.assertEqual(detail["state"], "not_reviewed")
        finally:
            server.shutdown()
            server.server_close()

    def test_no_reviews_at_all(self):
        store = DashboardStore(self.root / "history.sqlite3", self.root / "w.json", self.exports,
                               ai_review_directory=self.root / "elsewhere")
        self.assertFalse(store.ai_review("RUN")["available"])

    def test_readable_writes_known_fields_as_words(self):
        self.assertEqual(
            readable("pit_sales_yield beats net_margin_ttm; pit_unknown_thing stays"),
            "sales yield beats net margin; pit_unknown_thing stays",
        )
        self.assertIsNone(readable(None))


if __name__ == "__main__":
    unittest.main()
