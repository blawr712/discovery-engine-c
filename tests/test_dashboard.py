from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from src.dashboard import DASHBOARD_HTML, DashboardStore, create_dashboard_server
from src.history import index_saved_run
from src.run_state import RunState


class DashboardTests(unittest.TestCase):
    def test_read_only_store_exposes_overview_candidates_timeline_and_weekly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "runs"
            database = root / "history.sqlite3"
            old_id = self._save(runs, "old", datetime(2026, 8, 1, tzinfo=timezone.utc), [
                self._row("AAA", "FILTERED", 40, "US"),
                self._row("BBB", "OK", 70, "CA"),
            ])
            new_id = self._save(runs, "new", datetime(2026, 8, 8, tzinfo=timezone.utc), [
                self._row("AAA", "OK", 80, "US"),
                self._row("BBB", "FILTERED", 30, "CA"),
            ])
            index_saved_run(database, runs, old_id)
            index_saved_run(database, runs, new_id)
            watchlist_path = root / "watchlists.json"
            store = DashboardStore(database, watchlist_path)

            overview = store.overview()
            candidates = store.candidates(new_id, status="OK", country="US")
            timeline = store.ticker_history("aaa")
            detail = store.candidate_detail("aaa", new_id)
            comparison = store.compare_candidates(["aaa", "bbb"], new_id)
            watchlist = store.create_watchlist("Research queue")
            store.add_to_watchlist(watchlist["id"], "aaa")
            watchlists = store.watchlists(new_id)
            weekly = store.weekly_report()

            self.assertEqual(overview["run_count"], 2)
            self.assertEqual(overview["result_count"], 4)
            self.assertEqual(overview["latest_price_coverage_percent"], 0)
            self.assertEqual(candidates["rows"][0]["ticker"], "AAA")
            self.assertEqual(timeline["appearances"], 2)
            self.assertEqual(detail["candidate"]["scores"]["discovery"]["value"], 80)
            self.assertEqual(detail["candidate"]["scores"]["discovery"]["descriptor"], "Top tier")
            self.assertIn("discovery_score", detail["glossary"])
            self.assertEqual(comparison["tickers"], ["AAA", "BBB"])
            self.assertEqual(comparison["candidate_count"], 2)
            self.assertEqual(
                comparison["candidates"][0]["fundamental_score"]["value"], None
            )
            tracked = watchlists["watchlists"][0]["items"][0]
            self.assertEqual(watchlists["previous_run_id"], old_id)
            self.assertIn("fingerprints differ", watchlists["comparison_warnings"][0])
            self.assertEqual(tracked["ticker"], "AAA")
            self.assertEqual(tracked["current_status"], "OK")
            self.assertEqual(tracked["previous_status"], "FILTERED")
            self.assertEqual(tracked["score_change"], 40)
            store.remove_from_watchlist(watchlist["id"], "AAA")
            store.delete_watchlist(watchlist["id"])
            self.assertEqual(store.watchlists(new_id)["watchlists"], [])
            self.assertEqual(weekly["promotions_to_ok"][0]["ticker"], "AAA")
            self.assertNotIn("rows", weekly)

    def test_dashboard_asset_is_self_contained(self):
        html = DASHBOARD_HTML.read_text(encoding="utf-8")

        self.assertIn("Research Terminal", html)
        self.assertIn("/api/candidates", html)
        self.assertIn("/api/candidate/", html)
        self.assertIn("adjusted close", html)
        self.assertIn("color-scheme:dark", html)
        self.assertIn("/api/compare", html)
        self.assertIn("/api/watchlists", html)
        self.assertIn("Official score", html)
        self.assertIn("moving_averages", html)
        self.assertIn("Vs benchmark", html)
        self.assertIn("Candles", html)
        self.assertIn("exponential_moving_averages", html)
        self.assertIn("bollinger_bands", html)
        self.assertIn("Legacy close-only snapshot", html)
        self.assertIn("Moonshot Discovery", html)
        self.assertIn("/api/moonshot", html)
        self.assertIn("Risk of ruin", html)
        self.assertIn("Forward baseline", html)
        self.assertNotIn("https://", html)
        self.assertIn("/assets/fonts/InterVariable.woff2", html)

    def test_moonshot_http_endpoint_uses_explicit_artifact_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "runs"
            database = root / "history.sqlite3"
            run_id = self._save(
                runs, "moonshot", datetime(2026, 9, 5, tzinfo=timezone.utc),
                [self._row("AAA", "FILTERED", 40, "US")],
            )
            index_saved_run(database, runs, run_id)
            artifacts = root / "exports"
            artifacts.mkdir()
            (artifacts / f"moonshot_analysis_{run_id}.json").write_text(
                json.dumps({
                    "run_id": run_id, "model_version": "test",
                    "analysis_warning": "Not a forecast.",
                    "summary": {"candidate_count": 1},
                    "market_evidence_summary": {},
                    "candidates": [{
                        "ticker": "AAA", "company_name": "AAA Company",
                        "country": "US", "sector": "Technology",
                        "size_tier": "nano_cap",
                        "classification": "priority_research",
                        "moonshot_rank": 1, "upside_score": 80,
                        "risk_of_ruin_score": 30,
                        "moonshot_confidence": 90,
                        "market_risk_confidence": 100,
                    }],
                }),
                encoding="utf-8",
            )
            server = create_dashboard_server(
                database, port=0, moonshot_directory=artifacts,
            )
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                payload = self._request(
                    f"http://127.0.0.1:{server.server_address[1]}"
                    f"/api/moonshot?run_id={run_id}"
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

        self.assertTrue(payload["available"])
        self.assertEqual(payload["rows"][0]["ticker"], "AAA")

    def test_comparison_requires_two_to_five_unique_tickers(self):
        store = DashboardStore(Path("missing.sqlite3"))

        with self.assertRaisesRegex(ValueError, "2 to 5"):
            store.compare_candidates(["AAA", "aaa"])
        with self.assertRaisesRegex(ValueError, "2 to 5"):
            store.compare_candidates(["A", "B", "C", "D", "E", "F"])

    def test_watchlist_rejects_ticker_missing_from_indexed_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "runs"
            database = root / "history.sqlite3"
            run_id = self._save(
                runs, "one", datetime(2026, 8, 1, tzinfo=timezone.utc),
                [self._row("AAA", "OK", 80, "US")],
            )
            index_saved_run(database, runs, run_id)
            store = DashboardStore(database, root / "watchlists.json")
            watchlist = store.create_watchlist("Ideas")

            with self.assertRaisesRegex(ValueError, "not present"):
                store.add_to_watchlist(watchlist["id"], "MISSING")

    def test_watchlist_http_workflow(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / "runs"
            database = root / "history.sqlite3"
            run_id = self._save(
                runs, "one", datetime(2026, 8, 1, tzinfo=timezone.utc),
                [self._row("AAA", "OK", 80, "US")],
            )
            index_saved_run(database, runs, run_id)
            server = create_dashboard_server(
                database, port=0, watchlist_path=root / "watchlists.json"
            )
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                created = self._request(
                    base_url + "/api/watchlists", "POST", {"name": "Ideas"}
                )
                self._request(
                    base_url + f"/api/watchlists/{created['id']}/items",
                    "POST", {"ticker": "AAA"},
                )
                payload = self._request(
                    base_url + f"/api/watchlists?run_id={run_id}"
                )
                self.assertEqual(
                    payload["watchlists"][0]["items"][0]["ticker"], "AAA"
                )
                with urlopen(base_url + "/assets/fonts/InterVariable.woff2", timeout=3) as font:
                    self.assertEqual(font.headers["Content-Type"], "font/woff2")
                    self.assertEqual(font.read(4), b"wOF2")
                with self.assertRaises(HTTPError) as missing:
                    urlopen(base_url + "/assets/fonts/../index.html", timeout=3)
                self.assertEqual(missing.exception.code, 404)
                saved = self._request(
                    base_url + "/api/notes/aaa", "POST",
                    {"status": "researching", "tags": "cheap, Cheap", "note": "Read the 10-K."},
                )
                self.assertEqual(saved["ticker"], "AAA")
                self.assertEqual(saved["entry"]["tags"], ["cheap"])
                notes = self._request(base_url + "/api/notes")
                self.assertEqual(notes["notes"]["AAA"]["note"], "Read the 10-K.")
                self.assertIn("set_aside", notes["statuses"])
                self.assertTrue((root / "company_notes.json").exists())
                with self.assertRaises(HTTPError) as rejected:
                    self._request(base_url + "/api/notes/AAA", "POST", {"status": "buy"})
                self.assertEqual(rejected.exception.code, 400)
                cleared = self._request(base_url + "/api/notes/AAA", "POST", {"note": ""})
                self.assertIsNone(cleared["entry"])
                sparks = self._request(
                    base_url + f"/api/sparklines?run_id={run_id}&tickers=AAA,ZZZ"
                )
                self.assertEqual(sparks["series"], {})
                self._request(
                    base_url + f"/api/watchlists/{created['id']}/items/AAA",
                    "DELETE",
                )
                self._request(
                    base_url + f"/api/watchlists/{created['id']}", "DELETE"
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_sparklines_thin_the_series_and_skip_unverified_prices(self):
        closes = [10 + index * 0.1 for index in range(251)]
        points = [
            {"date": f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}", "close": close,
             "open": close, "high": close, "low": close, "volume": 1000.0,
             "dividend": 0.0, "split": 0.0}
            for index, close in enumerate(closes)
        ]
        broken = [dict(point) for point in points]
        for point in broken[125:]:
            for field in ("open", "high", "low", "close"):
                point[field] = point[field] / 10

        def snapshot(_connection, run_id, ticker):
            chosen = {"AAA": points, "BAD": broken}.get(ticker)
            return None if chosen is None else {
                "run_id": run_id, "ticker": ticker, "points": chosen,
                "start_date": chosen[0]["date"], "end_date": chosen[-1]["date"],
                "point_count": len(chosen), "source_mtime": None,
            }

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_id = self._save(
                root / "runs", "one", datetime(2026, 8, 1, tzinfo=timezone.utc),
                [self._row("AAA", "OK", 80, "US")],
            )
            index_saved_run(root / "history.sqlite3", root / "runs", run_id)
            store = DashboardStore(root / "history.sqlite3")
            with patch("src.dashboard.load_price_snapshot", snapshot):
                result = store.sparklines(run_id, ["aaa", "AAA", "BAD", "NONE", ""])
            self.assertEqual(list(result["series"]), ["AAA"])
            series = result["series"]["AAA"]
            self.assertLessEqual(len(series["closes"]), 40)
            self.assertEqual(series["closes"][-1], round(closes[-1], 4))
            self.assertEqual(series["first"], closes[0])
            self.assertEqual(series["high"], closes[-1])
            self.assertEqual(store.sparklines(None, ["AAA"])["series"], {})

    @staticmethod
    def _request(url, method="GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        with urlopen(request, timeout=3) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _row(ticker, status, score, country):
        return {
            "ticker": ticker, "company_name": f"{ticker} Company",
            "status": status, "country": country, "sector": "Technology",
            "exchange": "NASDAQ", "discovery_score": score,
            "score_confidence": 80, "fundamental_confidence": 60,
            "fundamental_data_quality": "fresh",
        }

    @staticmethod
    def _save(runs, fingerprint, now, rows):
        state = RunState.start_or_resume(
            runs, fingerprint, len(rows), clock=lambda: now,
        )
        for position, row in enumerate(rows):
            state.record_result(position, row)
        state.complete(rows, "report.csv")
        return state.run_id


if __name__ == "__main__":
    unittest.main()
