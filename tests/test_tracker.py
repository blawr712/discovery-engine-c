"""The since-frozen tracker: frozen cohorts measured from the freeze-date close."""

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from urllib.request import Request, urlopen

from src import tracker
from src.dashboard import DashboardStore, create_dashboard_server
from src.history import index_saved_run
from tests.test_dashboard_queue import ROWS, _save_run

RUN = "20261116T213027Z-abc"
AS_OF = "2026-11-16T23:46:43+00:00"
HORIZONS = {"1M": {"eligible_at": "2026-12-16T23:46:43+00:00"}, "6M": {"eligible_at": "2027-05-17T23:46:43+00:00"}}

SERIES = {
    "SPY": [("2026-11-13", 100.0), ("2026-11-16", 100.0), ("2026-11-17", 101.0), ("2026-11-18", 102.0), ("2026-11-23", 104.0)],
    "IWM": [("2026-11-16", 50.0), ("2026-11-23", 51.0)],
    "XIU.TO": [("2026-11-16", 30.0), ("2026-11-18", 33.0)],
    "AAA": [("2026-11-16", 10.0), ("2026-11-17", 11.0), ("2026-11-18", 12.0)],
    # No bar on the freeze date: the entry is the close before it, as in the forward test.
    "BBB": [("2026-11-13", 20.0), ("2026-11-17", 18.0), ("2026-11-23", 19.0)],
    "DR.TO": [("2026-11-16", 5.0), ("2026-11-18", 5.5)],
    # Stops trading a week before the market's last close.
    "EEE": [("2026-11-16", 10.0), ("2026-11-17", 9.0)],
    "BIG": [("2026-11-16", 200.0), ("2026-11-23", 210.0)],
}


def _research_row(ticker, rank, classification="queue_top_n", benchmark="SPY"):
    return {
        "ticker": ticker, "company_name": f"{ticker} Inc", "sector": "Technology",
        "classification": classification, "research_rank": rank, "benchmark": benchmark,
        "horizons": HORIZONS,
    }


def write_cohort(exports: Path) -> None:
    exports.mkdir(parents=True, exist_ok=True)
    research = {
        "baseline_as_of": AS_OF, "model_version": "v3.2-shadow-composite", "kind": "research",
        "candidates": [
            _research_row("AAA", 1), _research_row("BBB", 2), _research_row("DR.TO", 3, benchmark="XIU.TO"),
            _research_row("EEE", 4), _research_row("CCC", 5), _research_row("ZZZ", 900, "v3_quintile_3"),
        ],
    }
    large = {
        "baseline_as_of": AS_OF, "model_version": "large-cap-v1", "kind": "large_cap",
        "candidates": [
            {"ticker": "BIG", "company_name": "Big Co", "classification": "improvement_top_25",
             "improvement_rank": 1, "benchmark": "SPY", "horizons": HORIZONS},
            {"ticker": "MID", "classification": "improvement_quintile_3", "benchmark": "SPY", "horizons": HORIZONS},
        ],
    }
    (exports / f"research_forward_baseline_{RUN}_v3.2-shadow-composite.json").write_text(json.dumps(research), encoding="utf-8")
    (exports / f"large_cap_forward_baseline_{RUN}_large-cap-v1.json").write_text(json.dumps(large), encoding="utf-8")
    (exports / f"discovery_scores_{RUN}.csv").write_text(
        "ticker,exchange\nAAA,NMS\nBBB,NYQ\nDR.TO,TOR\nBIG,ASE\n", encoding="utf-8",
    )


def fake_fetch(calls=None, data=SERIES):
    def fetch(tickers, start):
        if calls is not None:
            calls.append((list(tickers), start))
        return {ticker: list(data[ticker]) for ticker in tickers if ticker in data}
    return fetch


REVIEWS = [
    {"ticker": "AAA", "state": "caution", "position": 1},
    {"ticker": "BBB", "state": "avoid", "position": 2},
    {"ticker": "DR.TO", "state": "clear", "position": 3},
    {"ticker": "EEE", "state": "not_reviewed", "position": 4},
    {"ticker": "CCC", "state": "awaiting", "position": 5},
]

NOW = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)


def _daily(base, step, first=date(2025, 1, 1), last=date(2026, 11, 25)):
    """Weekday bars rising by ``step`` a day, so averages and rebasing are easy to check."""
    bars, day, close = [], first, base
    while day <= last:
        if day.weekday() < 5:
            bars.append({"time": day.isoformat(), "open": close, "high": close + 1, "low": close - 0.5,
                         "close": close, "volume": 1000})
            close = round(close + step, 6)
        day += timedelta(days=1)
    return bars


DAILY_BARS = {"AAA": _daily(10.0, 0.01), "SPY": _daily(100.0, 0.05), "BIG": _daily(200.0, 0.1)}
INTRADAY_BARS = {
    ticker: [{"time": 1795771800 + 300 * index, "open": base, "high": base + 0.2, "low": base - 0.2,
              "close": base + index * 0.01, "volume": 10} for index in range(6)]
    for ticker, base in (("AAA", 12.0), ("SPY", 104.0))
}


def fake_bars(calls=None):
    def fetch(ticker, start, interval):
        if calls is not None:
            calls.append((ticker, start, interval))
        source = DAILY_BARS if interval in ("1d", "1wk") else INTRADAY_BARS
        return [dict(bar) for bar in source.get(ticker, [])]
    return fetch


class Fixture:
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.exports = self.root / "data" / "exports"
        self.prices = self.root / "data" / "cache" / "tracker"
        write_cohort(self.exports)

    def tearDown(self):
        self.temporary.cleanup()

    def view(self, review_names=REVIEWS):
        cohort = tracker.build_cohort(self.exports, RUN, review_names)
        prices = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(), clock=lambda: NOW)
        return tracker.build_view(cohort, prices, now=NOW)


class TrackerTests(Fixture, unittest.TestCase):
    def test_cohort_is_the_reviewed_names_else_the_frozen_top(self):
        self.assertEqual(tracker.frozen_runs(self.exports), [RUN])
        reviewed = tracker.build_cohort(self.exports, RUN, REVIEWS, "not frozen")
        screen, large = reviewed["groups"]
        self.assertEqual(screen["label"], "Top 5 of the v3 screen · AI-reviewed (not frozen)")
        self.assertEqual([name["state"] for name in screen["names"]][:2], ["caution", "avoid"])
        self.assertEqual(screen["as_of"], "2026-11-16")
        self.assertEqual(screen["results_due"]["1M"], "2026-12-16")
        self.assertEqual([name["ticker"] for name in large["names"]], ["BIG"])
        plain = tracker.build_cohort(self.exports, RUN)["groups"][0]
        self.assertEqual(plain["label"], "Top 5 of the v3 screen")
        self.assertNotIn("ZZZ", [name["ticker"] for name in plain["names"]])
        self.assertIsNone(plain["names"][0]["state"])
        self.assertIsNone(tracker.build_cohort(self.exports, "OTHER"))

    def test_returns_are_measured_like_the_forward_test(self):
        view = self.view()
        screen = view["groups"][0]
        rows = {row["ticker"]: row for row in screen["rows"]}
        self.assertEqual(rows["AAA"]["entry_date"], "2026-11-16")
        self.assertEqual(rows["AAA"]["return_percent"], 20.0)
        # Benchmark measured over the name's own window: Nov 16 to Nov 18.
        self.assertEqual(rows["AAA"]["benchmark_return_percent"], 2.0)
        self.assertEqual(rows["AAA"]["excess_percent"], 18.0)
        self.assertEqual(rows["AAA"]["day_change_percent"], 9.09)
        self.assertEqual(rows["BBB"]["entry_date"], "2026-11-13")
        self.assertEqual(rows["BBB"]["return_percent"], -5.0)
        self.assertEqual(rows["DR.TO"]["benchmark"], "XIU.TO")
        self.assertEqual(rows["DR.TO"]["excess_percent"], 0.0)
        self.assertEqual(rows["EEE"]["status"], "stopped")
        self.assertEqual(rows["EEE"]["return_percent"], -10.0)
        self.assertEqual(rows["CCC"]["status"], "no_prices")
        summary = screen["summary"]
        self.assertEqual(summary["measured"], 4)
        self.assertEqual(summary["missing"], ["CCC"])
        self.assertEqual(summary["stopped"], ["EEE"])
        self.assertEqual(summary["best"][0]["ticker"], "AAA")
        self.assertEqual(summary["mean_return"], round((20 - 5 + 10 - 10) / 4, 2))
        self.assertEqual(screen["references"]["SPY"], 4.0)
        self.assertEqual(screen["trading_days"], 3)
        self.assertEqual(screen["next_result"], {"horizon": "1M", "date": "2026-12-16"})
        # Equal weight on Nov 17: AAA +10, BBB -10, DR.TO held at entry, EEE -10.
        self.assertEqual(screen["cohort_path"][1], {"date": "2026-11-17", "value": -2.5})
        self.assertEqual(screen["cohort_path"][0]["value"], 0.0)

    def test_verdict_split(self):
        verdicts = {item["key"]: item for item in self.view()["groups"][0]["verdicts"]}
        self.assertEqual(verdicts["kept"]["names"], 2)
        self.assertEqual(verdicts["kept"]["mean_return"], 15.0)
        self.assertEqual(verdicts["avoid"]["mean_return"], -5.0)
        self.assertEqual(verdicts["no_verdict"]["names"], 2)
        self.assertEqual(verdicts["no_verdict"]["measured"], 1)
        self.assertEqual(self.view(None)["groups"][0]["verdicts"], [])

    def test_a_failed_fetch_keeps_the_stored_prices(self):
        cohort = tracker.build_cohort(self.exports, RUN)
        first = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(), clock=lambda: NOW)
        partial = {ticker: points for ticker, points in SERIES.items() if ticker != "AAA"}
        second = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(data=partial), clock=lambda: NOW)
        self.assertIn("AAA", second["failed"])
        self.assertEqual(second["series"]["AAA"], first["series"]["AAA"])
        later = datetime(2026, 11, 27, tzinfo=timezone.utc)
        dead = tracker.refresh_prices(self.prices, cohort, fetch=lambda tickers, start: {}, clock=lambda: later)
        self.assertIn("error", dead)
        self.assertEqual(dead["fetched_at"], NOW.isoformat())
        self.assertEqual(dead["last_attempt_at"], later.isoformat())
        self.assertEqual(dead["series"]["AAA"], first["series"]["AAA"])

    def test_fetch_window_and_refresh_timing(self):
        calls = []
        cohort = tracker.build_cohort(self.exports, RUN)
        prices = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(calls), clock=lambda: NOW)
        tickers, start = calls[0]
        self.assertEqual(start, date(2026, 11, 2))
        self.assertTrue({"AAA", "DR.TO", "XIU.TO", "SPY", "IWM", "BIG"} <= set(tickers))
        self.assertFalse(tracker.refresh_due(prices, NOW))
        self.assertTrue(tracker.refresh_due(prices, datetime(2026, 11, 26, 3, 20, tzinfo=timezone.utc)))
        self.assertTrue(tracker.refresh_due(None))

    def test_intraday_only_while_the_market_is_open(self):
        cohort = tracker.build_cohort(self.exports, RUN)
        prices = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(), clock=lambda: NOW)
        # 2026-11-23 19:00 UTC is 2 pm in New York, on the market's last date.
        prices["fetched_at"] = "2026-11-23T19:00:00+00:00"
        self.assertTrue(tracker.build_view(cohort, prices, now=NOW)["intraday"])
        prices["fetched_at"] = "2026-11-23T22:00:00+00:00"
        self.assertFalse(tracker.build_view(cohort, prices, now=NOW)["intraday"])

    def test_tradingview_export(self):
        self.assertEqual(tracker.tradingview_symbol("DR.TO", "TOR"), "TSX:DR")
        self.assertEqual(tracker.tradingview_symbol("ABC.V"), "TSXV:ABC")
        self.assertEqual(tracker.tradingview_symbol("BRK-B", "NYQ"), "NYSE:BRK.B")
        self.assertEqual(tracker.tradingview_symbol("GTE", "ASE"), "AMEX:GTE")
        self.assertEqual(tracker.tradingview_symbol("NEWCO", ""), "NEWCO")
        text = self.view()["tradingview"]
        self.assertTrue(text.startswith("###Top 5 of the v3 screen - Clear or caution,NASDAQ:AAA,TSX:DR,"))
        self.assertIn("###Top 5 of the v3 screen - Avoid,NYSE:BBB", text)
        self.assertIn("###Large-cap top 1,AMEX:BIG", text)
        self.assertTrue(text.endswith("###Benchmarks,AMEX:IWM,AMEX:SPY,TSX:XIU"))
        self.assertNotIn("\n", text)
        self.assertEqual(self.view()["yahoo_tickers"], "AAA,BBB,DR.TO,EEE,CCC,BIG")


class ChartTests(Fixture, unittest.TestCase):
    def chart(self, ticker="AAA", range_key=None, calls=None, fetch=None):
        cohort = tracker.build_cohort(self.exports, RUN, REVIEWS)
        prices = tracker.refresh_prices(self.prices, cohort, fetch=fake_fetch(), clock=lambda: NOW)
        return tracker.chart_view(cohort, prices, ticker, range_key, fetch_bars=fetch or fake_bars(calls), now=NOW)

    def test_daily_chart_marks_the_freeze_and_rebases_the_benchmark_there(self):
        calls = []
        view = self.chart(calls=calls)
        self.assertEqual(view["range"], "frozen")
        # 183 days before Nov 25 (New York) reaches further back than 60 days before the freeze.
        start = date(2026, 5, 26)
        self.assertEqual(calls, [("AAA", start - timedelta(days=300), "1d"), ("SPY", start - timedelta(days=300), "1d")])
        self.assertGreaterEqual(view["bars"][0]["time"], start.isoformat())
        self.assertEqual(view["freeze_time"], "2026-11-16")
        self.assertEqual(view["rebase"], {"time": "2026-11-16", "basis": "freeze"})
        bars = {bar["time"]: bar for bar in view["bars"]}
        line = {point["time"]: point["value"] for point in view["benchmark_line"]}
        spy = {bar["time"]: bar["close"] for bar in DAILY_BARS["SPY"]}
        own = bars["2026-11-16"]["close"]
        self.assertAlmostEqual(line["2026-11-16"], own)
        self.assertAlmostEqual(line["2026-11-25"], own * spy["2026-11-25"] / spy["2026-11-16"], places=5)
        # The averages start with the first bar shown, from history fetched before it.
        fifty = view["averages"][0]
        self.assertEqual(fifty["window"], 50)
        self.assertEqual(fifty["points"][0]["time"], view["bars"][0]["time"])
        closes = [bar["close"] for bar in DAILY_BARS["AAA"]]
        last = closes.index(view["bars"][-1]["close"])
        self.assertAlmostEqual(fifty["points"][-1]["value"], sum(closes[last - 49:last + 1]) / 50, places=5)
        self.assertEqual(view["row"]["state"], "caution")
        self.assertEqual(view["group"]["key"], "screen")
        self.assertEqual([name["ticker"] for name in view["list"][0]["names"]], ["AAA", "BBB", "DR.TO", "EEE", "CCC"])
        self.assertEqual(view["list"][1]["names"][0]["ticker"], "BIG")
        self.assertNotIn("path", view["row"])
        self.assertIsNone(view["error"])
        self.assertEqual(view["links"]["tradingview"], "https://www.tradingview.com/chart/?symbol=NASDAQ%3AAAA")
        self.assertEqual(self.chart(ticker="DR.TO")["links"]["yahoo"], "https://finance.yahoo.com/quote/DR.TO")

    def test_intraday_chart_rebases_at_its_first_bar(self):
        view = self.chart(range_key="5d")
        self.assertTrue(view["intraday"])
        self.assertEqual(view["interval"], "5m")
        self.assertIsNone(view["freeze_time"])
        self.assertEqual(view["rebase"]["basis"], "range_start")
        self.assertEqual(view["averages"], [])
        self.assertAlmostEqual(view["benchmark_line"][0]["value"], view["bars"][0]["close"])
        self.assertEqual(view["cache_minutes"], 5)

    def test_weekly_and_unknown_ranges(self):
        weekly = self.chart(range_key="5y")
        self.assertEqual(weekly["interval"], "1wk")
        self.assertEqual(weekly["freeze_time"], "2026-11-16")
        self.assertEqual(self.chart(range_key="bogus")["range"], "frozen")
        self.assertIsNone(self.chart(ticker="NOPE"))
        self.assertEqual(self.chart(ticker="big")["group"]["key"], "large_cap")

    def test_no_bars_is_reported_not_raised(self):
        view = self.chart(ticker="BBB")
        self.assertEqual(view["bars"], [])
        self.assertEqual(view["benchmark_line"], [])
        self.assertIn("returned no", view["error"])
        missing_benchmark = self.chart(fetch=lambda ticker, start, interval: DAILY_BARS["AAA"] if ticker == "AAA" else [])
        self.assertTrue(missing_benchmark["bars"])
        self.assertIn("benchmark SPY", missing_benchmark["error"])

    def test_bars_are_cleaned(self):
        cleaned = tracker._clean_bars([
            {"time": "2026-11-17", "open": 2, "high": 1.5, "low": 1, "close": 1.8, "volume": float("nan")},
            {"time": "2026-11-16", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 5},
            {"time": "2026-11-16", "open": 1, "high": 2, "low": 0.5, "close": 1.6, "volume": 5},
            {"time": "2026-11-18", "open": 0, "high": 2, "low": 1, "close": 1.5},
            {"time": "2026-11-19", "open": float("nan"), "high": 2, "low": 1, "close": 1.5},
            {"time": "not a date", "open": 1, "high": 2, "low": 1, "close": 1.5},
            {"time": 1.5, "open": 1, "high": 2, "low": 1, "close": 1.5},
        ])
        self.assertEqual([bar["time"] for bar in cleaned], ["2026-11-16", "2026-11-17"])
        self.assertEqual(cleaned[0]["close"], 1.6)
        # A high below the open is raised to it; a missing volume is zero.
        self.assertEqual(cleaned[1]["high"], 2.0)
        self.assertEqual(cleaned[1]["volume"], 0.0)


class TrackerDashboardTests(Fixture, unittest.TestCase):
    def store(self, calls=None, bar_calls=None):
        return DashboardStore(
            self.root / "history.sqlite3", self.root / "w.json", self.exports,
            ai_review_directory=self.root / "ai_review", price_fetcher=fake_fetch(calls),
            bar_fetcher=fake_bars(bar_calls),
        )

    def test_chart_reuses_bars_and_adds_the_screen_numbers(self):
        (self.exports / f"research_queue_{RUN}.json").write_text(json.dumps({"queue": [
            {"ticker": "AAA", "research_rank": 1, "score_v3": 81.5, "v3_quintile": 5, "screen_status": "passes",
             "pit_market_cap": 2.5e8, "pit_operating_margin_ttm": 0.2},
        ]}), encoding="utf-8")
        bar_calls = []
        store = self.store(bar_calls=bar_calls)
        first = store.tracker_chart("aaa", RUN)
        self.assertTrue(first["available"])
        self.assertEqual(first["screen"]["research_rank"], 1)
        self.assertEqual([item["field"] for item in first["screen"]["figures"]], ["pit_operating_margin_ttm"])
        self.assertEqual(first["screen"]["figures"][0]["kind"], "ratio")
        store.tracker_chart("AAA", RUN)
        self.assertEqual(len(bar_calls), 2)
        # SPY is reused for another name; an empty answer is asked for again.
        store.tracker_chart("BIG", RUN)
        self.assertEqual([call[0] for call in bar_calls], ["AAA", "SPY", "BIG"])
        self.assertIsNone(store.tracker_chart("BIG", RUN)["screen"])
        store.tracker_chart("BBB", RUN)
        store.tracker_chart("BBB", RUN)
        self.assertEqual([call[0] for call in bar_calls].count("BBB"), 2)
        missing = store.tracker_chart("NOPE", RUN)
        self.assertFalse(missing["available"])
        self.assertIn("NOPE is not tracked", missing["message"])

    def test_store_reads_stored_prices_and_fetches_only_on_refresh(self):
        calls = []
        store = self.store(calls)
        self.assertEqual(store.tracker_directory, self.root / "data" / "cache" / "tracker")
        before = store.tracker()
        self.assertTrue(before["available"])
        self.assertFalse(before["has_prices"])
        self.assertTrue(before["refresh_due"])
        self.assertEqual(calls, [])
        after = store.tracker_refresh(RUN)
        self.assertEqual(len(calls), 1)
        self.assertTrue(after["has_prices"])
        self.assertEqual(after["runs"], [RUN])
        # A second refresh within the minute reuses the first.
        store.tracker_refresh(RUN)
        self.assertEqual(len(calls), 1)
        self.assertTrue(store.tracker("missing-run")["has_prices"])

    def test_no_frozen_cohort(self):
        store = DashboardStore(self.root / "history.sqlite3", self.root / "w.json", self.root / "elsewhere")
        self.assertFalse(store.tracker()["available"])

    def test_http_endpoints(self):
        index_saved_run(self.root / "history.sqlite3", self.root / "runs", _save_run(self.root / "runs", ROWS))
        server = create_dashboard_server(
            self.root / "history.sqlite3", port=0, moonshot_directory=self.exports,
            ai_review_directory=self.root / "ai_review", price_fetcher=fake_fetch(), bar_fetcher=fake_bars(),
        )
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}"
            listing = json.loads(urlopen(f"{base}/api/tracker").read())
            self.assertFalse(listing["has_prices"])
            request = Request(f"{base}/api/tracker/refresh", data=json.dumps({"run_id": RUN}).encode(),
                              headers={"Content-Type": "application/json"}, method="POST")
            refreshed = json.loads(urlopen(request).read())
            self.assertTrue(refreshed["has_prices"])
            self.assertEqual(refreshed["groups"][1]["rows"][0]["ticker"], "BIG")
            chart = json.loads(urlopen(f"{base}/api/tracker/chart?ticker=AAA&run_id={RUN}&range=5d").read())
            self.assertEqual(chart["interval"], "5m")
            self.assertEqual(chart["row"]["return_percent"], 20.0)
            library = urlopen(f"{base}/assets/vendor/lightweight-charts.js")
            self.assertEqual(library.headers["Content-Type"], "text/javascript; charset=utf-8")
            self.assertIn(b"Lightweight Charts", library.read(400))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
