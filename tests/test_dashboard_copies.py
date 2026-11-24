"""A rescored copy of a run is listed but never taken for the latest run."""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from src.dashboard import DashboardStore
from src.history import index_saved_run
from src.history_reporting import build_ticker_history
from src.run_state import RunState, copy_saved_run


class RescoredCopyTests(unittest.TestCase):
    def test_copy_is_listed_but_not_latest_or_previous(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs, database = root / "runs", root / "history.sqlite3"
            run_ids = []
            for day in (19, 20):
                done = datetime(2026, 10, day, tzinfo=timezone.utc)
                state = RunState.start_or_resume(runs, f"fp{day}", 1, clock=lambda done=done: done)
                row = {"ticker": "AAA", "status": "OK", "country": "US"}
                state.record_result(0, row)
                state.complete([row], "report.csv")
                run_ids.append(state.run_id)
            older, newer = run_ids
            # The copy's ID sorts after the original's, as a suffix does.
            copy_id = newer + "-rescored"
            copy_saved_run(runs, newer, copy_id)
            for run_id in (older, newer, copy_id):
                index_saved_run(database, runs, run_id)

            store = DashboardStore(database, root / "w.json", root)
            overview = store.overview()
            self.assertEqual([run["run_id"] for run in overview["runs"]], [newer, copy_id, older])
            self.assertEqual(overview["latest_run_id"], newer)
            self.assertEqual(overview["runs"][1]["copied_from_run_id"], newer)
            self.assertEqual(store.candidates()["run_id"], newer)
            self.assertEqual(store.watchlists()["selected_run_id"], newer)
            self.assertEqual(store.watchlists()["previous_run_id"], older)
            self.assertEqual(store.watchlists(copy_id)["previous_run_id"], older)
            timeline = build_ticker_history(database, "AAA")["timeline"]
            self.assertEqual([point["run_id"] for point in timeline], [older, newer])


if __name__ == "__main__":
    unittest.main()
