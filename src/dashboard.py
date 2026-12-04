"""Local dashboard for read-only history and explicit watchlist workflows."""

from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import threading
from urllib.parse import parse_qs, unquote, urlparse

from src.history import connect_history_read_only
from src.history_comparison import _candidate_ranks, _compare_ticker, _load_run
from src.history_reporting import build_ticker_history, build_weekly_report
from src.moonshot_dashboard import MoonshotDashboardStore, RUN_ID_PATTERN
from src.shadow_explainability import (
    SHADOW_GLOSSARY,
    explain_fundamentals,
    explain_insiders,
    explain_shadow_models,
)
from src.score_explainability import (
    SCORE_GLOSSARY,
    explain_candidate,
    percentile_descriptor,
    score_percentiles,
)
from src.company_notes import STATUSES as NOTE_STATUSES, CompanyNoteStore
from src.config import BENCHMARKS
from src.price_performance import build_price_performance
from src.price_snapshots import load_price_snapshot
from src.watchlists import WatchlistStore


DASHBOARD_HTML = Path(__file__).with_name("dashboard_assets") / "index.html"


# A rescored copy of a run (--rescore-into) shares the original's completion
# time. It is listed after its original and never chosen as the latest run or
# as the run another is compared with.
COPIED_FROM_SQL = "json_extract(manifest_json, '$.copied_from_run_id')"
RUN_ORDER_SQL = f"ORDER BY completed_at DESC, {COPIED_FROM_SQL} IS NOT NULL, run_id DESC"
LATEST_RUN_SQL = f"SELECT run_id FROM runs WHERE {COPIED_FROM_SQL} IS NULL {RUN_ORDER_SQL} LIMIT 1"


class DashboardStore:
    """Bounded dashboard queries with isolated watchlist persistence."""

    def __init__(
        self,
        database_path: Path,
        watchlist_path: Path | None = None,
        moonshot_directory: Path | None = None,
        notes_path: Path | None = None,
        ai_review_directory: Path | None = None,
        tracker_directory: Path | None = None,
        price_fetcher=None,
        bar_fetcher=None,
    ):
        self.database_path = Path(database_path)
        self.note_store = CompanyNoteStore(
            notes_path or self.database_path.with_name("company_notes.json")
        )
        self.watchlist_store = WatchlistStore(
            watchlist_path or self.database_path.with_name("watchlists.json")
        )
        self.moonshot_store = MoonshotDashboardStore(
            moonshot_directory
            or self.database_path.parent.parent / "exports"
        )
        self.ai_review_directory = Path(
            ai_review_directory or self.moonshot_store.artifact_directory.parent / "ai_review"
        )
        self._review_cache: dict[str, tuple] = {}
        self._review_lock = threading.Lock()
        # The since-frozen tracker keeps its prices apart from the history
        # database, which stays read-only; they are fetched only on request.
        self.tracker_directory = Path(
            tracker_directory or self.moonshot_store.artifact_directory.parent / "cache" / "tracker"
        )
        self.price_fetcher = price_fetcher
        self._tracker_lock = threading.Lock()
        self._cohort_cache: dict[str, tuple] = {}
        # The chart view's bars live in memory only, reused for a few minutes.
        self.bar_fetcher = bar_fetcher
        self._bar_lock = threading.Lock()
        self._bar_cache: dict[tuple, tuple] = {}

    def overview(self) -> dict:
        with closing(connect_history_read_only(self.database_path)) as connection:
            runs = connection.execute(
                f"""SELECT run_id, completed_at, universe_size, completed_count,
                          fingerprint, {COPIED_FROM_SQL}
                   FROM runs {RUN_ORDER_SQL}"""
            ).fetchall()
            result_count = connection.execute(
                "SELECT COUNT(*) FROM results"
            ).fetchone()[0]
            originals = [row for row in runs if row[5] is None]
            latest_run_id = (originals or runs)[0][0] if runs else None
            latest_candidates = connection.execute(
                "SELECT COUNT(*) FROM results WHERE run_id = ? AND status = 'OK'",
                (latest_run_id,),
            ).fetchone()[0] if latest_run_id else 0
            try:
                latest_price_snapshots = connection.execute(
                    """SELECT COUNT(*) FROM price_snapshots
                       WHERE run_id = ? AND role = 'equity'""",
                    (latest_run_id,),
                ).fetchone()[0] if latest_run_id else 0
            except sqlite3.OperationalError as error:
                if "no such table" not in str(error).lower():
                    raise
                latest_price_snapshots = 0
        return {
            "run_count": len(runs),
            "result_count": result_count,
            "latest_run_id": latest_run_id,
            "latest_price_snapshot_count": latest_price_snapshots,
            "latest_candidate_count": latest_candidates,
            "latest_price_coverage_percent": round(
                latest_price_snapshots / latest_candidates * 100, 2
            ) if latest_candidates else 0,
            "runs": [
                {
                    "run_id": row[0], "completed_at": row[1],
                    "universe_size": row[2], "completed_count": row[3],
                    "fingerprint": row[4], "copied_from_run_id": row[5],
                }
                for row in runs
            ],
        }

    def candidates(
        self,
        run_id: str | None = None,
        status: str = "OK",
        country: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> dict:
        limit = max(1, min(int(limit), 200))
        with closing(connect_history_read_only(self.database_path)) as connection:
            if not run_id:
                latest = connection.execute(
                    LATEST_RUN_SQL
                ).fetchone()
                if latest is None:
                    return {"run_id": None, "total": 0, "rows": []}
                run_id = latest[0]
            exists = connection.execute(
                "SELECT 1 FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"Run is not indexed: {run_id}")
            payloads = connection.execute(
                "SELECT result_json FROM results WHERE run_id = ? ORDER BY position",
                (run_id,),
            ).fetchall()
        all_rows = [json.loads(payload) for payload, in payloads]
        ranks = _candidate_ranks({str(row.get("ticker")): row for row in all_rows})
        discovery_percentiles = score_percentiles(all_rows, "discovery_score")
        normalized_status = status.strip().upper() if status else ""
        normalized_country = country.strip().upper() if country else ""
        needle = search.strip().upper() if search else ""
        filtered = []
        for row in all_rows:
            ticker = str(row.get("ticker", ""))
            company = str(row.get("company_name", ""))
            if normalized_status and str(row.get("status", "")).upper() != normalized_status:
                continue
            if normalized_country and str(row.get("country", "")).upper() != normalized_country:
                continue
            if needle and needle not in ticker.upper() and needle not in company.upper():
                continue
            filtered.append({
                "ticker": ticker,
                "company_name": company or None,
                "status": row.get("status"),
                "rank": ranks.get(ticker),
                "discovery_percentile": discovery_percentiles.get(ticker),
                "discovery_descriptor": percentile_descriptor(
                    discovery_percentiles.get(ticker)
                ),
                "discovery_score": row.get("discovery_score"),
                "score_confidence": row.get("score_confidence"),
                "fundamental_confidence": row.get("fundamental_confidence"),
                "fundamental_data_quality": row.get("fundamental_data_quality"),
                "country": row.get("country"),
                "sector": row.get("sector"),
                "exchange": row.get("exchange"),
            })
        filtered.sort(key=lambda row: (
            row["rank"] is None,
            row["rank"] if row["rank"] is not None else 10**9,
            row["ticker"],
        ))
        return {"run_id": run_id, "total": len(filtered), "rows": filtered[:limit]}

    def ticker_history(self, ticker: str) -> dict:
        return build_ticker_history(self.database_path, ticker)

    def candidate_detail(self, ticker: str, run_id: str | None = None) -> dict:
        ticker = str(ticker).strip().upper()
        with closing(connect_history_read_only(self.database_path)) as connection:
            if not run_id:
                latest = connection.execute(
                    LATEST_RUN_SQL
                ).fetchone()
                if latest is None:
                    raise ValueError("No indexed runs are available")
                run_id = latest[0]
            payloads = connection.execute(
                "SELECT result_json FROM results WHERE run_id = ? ORDER BY position",
                (run_id,),
            ).fetchall()
        rows = [json.loads(payload) for payload, in payloads]
        lookup = {str(row.get("ticker", "")).upper(): row for row in rows}
        row = lookup.get(ticker)
        if row is None:
            raise ValueError(f"Ticker is not present in indexed run {run_id}: {ticker}")
        ranks = _candidate_ranks({str(item.get("ticker")): item for item in rows})
        discovery = score_percentiles(rows, "discovery_score")
        fundamental = score_percentiles(rows, "fundamental_score_normalized")
        with closing(connect_history_read_only(self.database_path)) as connection:
            equity_snapshot = load_price_snapshot(connection, run_id, ticker)
            benchmark_ticker = BENCHMARKS.get(str(row.get("country") or ""))
            benchmark_snapshot = (
                load_price_snapshot(connection, run_id, benchmark_ticker)
                if benchmark_ticker else None
            )
        performance = build_price_performance(equity_snapshot, benchmark_snapshot)
        if performance is not None:
            performance["currency"] = row.get("currency")
        queue_row = self._queue_row(run_id, ticker)
        return {
            "run_id": run_id,
            "shadow_models": explain_shadow_models(row),
            "fundamentals": explain_fundamentals(row),
            "insiders": explain_insiders(row),
            "model_ranks": {
                "official_rank": ranks.get(str(row.get("ticker"))),
                "score_v2_rank": row.get("score_v2_rank"),
                "score_v3_rank": row.get("score_v3_rank"),
                "research_rank": (queue_row or {}).get("research_rank"),
                "ranking_basis": (queue_row or {}).get("ranking_basis"),
                "screen_status": (queue_row or {}).get("screen_status"),
                "bank_earnings_yield_percentile": (queue_row or {}).get("bank_earnings_yield_percentile"),
                "v3_quintile": (queue_row or {}).get("v3_quintile"),
                "candidate_count": len(ranks),
            },
            "shadow_glossary": SHADOW_GLOSSARY,
            "candidate": explain_candidate(
                row,
                ranks.get(str(row.get("ticker"))),
                discovery.get(str(row.get("ticker"))),
                fundamental.get(str(row.get("ticker"))),
                candidate_count=len(ranks),
                discovery_median=_score_median(rows, "discovery_score"),
            ),
            "history": self.ticker_history(ticker),
            "glossary": SCORE_GLOSSARY,
            "price_performance": performance,
        }

    def research_queue(
        self,
        run_id: str | None = None,
        basis: str | None = None,
        country: str | None = None,
        sector: str | None = None,
        search: str | None = None,
        hide_excluded: bool = False,
        limit: int = 100,
        screen: str | None = None,
        sort: str | None = None,
    ) -> dict:
        """Return the exported research queue for a run, filtered and bounded.

        ``screen`` keeps one screen status; ``sort`` orders what is kept by
        queue position (the default), recent insider purchases, liquidity, or
        name. Ordering inside the screen is a research convenience, not a
        ranking the evidence supports.
        """
        run_id = run_id or self.overview()["latest_run_id"]
        document = self._export_document("research_queue", run_id)
        if document is None:
            return {
                "available": False, "run_id": run_id, "total": 0, "rows": [],
                "message": "No research queue is exported for this run. Rescore or rerun it.",
            }
        limit = max(1, min(int(limit), 10000))
        summary = document.get("summary", {})
        screen_available = "by_screen" in summary
        # A queue exported before the screen existed has no statuses to
        # filter on; show it whole rather than empty.
        screen_filter = (screen or "").strip() if screen_available else ""
        basis_filter = (basis or "").strip()
        country_filter = (country or "").strip().upper()
        sector_filter = (sector or "").strip()
        needle = (search or "").strip().upper()
        rows = []
        sectors = set()
        for row in document.get("queue", []):
            if row.get("sector"):
                sectors.add(str(row["sector"]))
            if basis_filter and str(row.get("ranking_basis")) != basis_filter:
                continue
            if country_filter and str(row.get("country") or "").upper() != country_filter:
                continue
            if sector_filter and str(row.get("sector") or "") != sector_filter:
                continue
            if needle and needle not in str(row.get("ticker", "")).upper() \
                    and needle not in str(row.get("company_name", "")).upper():
                continue
            if hide_excluded and row.get("score_v3_excluded"):
                continue
            if screen_filter == "passing":
                # Either lane: the v3 screen or the bank lane.
                if str(row.get("screen_status")) not in ("passes", "passes_bank_lane"):
                    continue
            elif screen_filter and str(row.get("screen_status")) != screen_filter:
                continue
            rows.append(row)
        rows = _sorted_queue(rows, sort)
        review = self._ai_reviews(run_id)
        if review["available"]:
            # A note beside each reviewed name; it never filters or orders.
            verdicts = review.pop("by_ticker")
            rows = [
                {**row, "ai_review": verdicts[str(row.get("ticker"))]}
                if str(row.get("ticker")) in verdicts else row
                for row in rows
            ]
        else:
            review.pop("by_ticker", None)
        return {
            "available": True,
            "run_id": run_id,
            "ai_review": review,
            "screen_available": screen_available,
            "summary": summary,
            "sectors": sorted(sectors),
            "total": len(rows),
            "rows": rows[:limit],
        }

    def evidence(self, run_id: str | None = None) -> dict:
        """Return the exported backtest evidence for a run, bounded for display."""
        run_id = run_id or self.overview()["latest_run_id"]
        document = self._export_document("backtest", run_id)
        fallback_from = None
        if document is None:
            # Backtests describe the models, not one run: show the newest
            # full-universe backtest and say which run produced it.
            fallback_from, document = self._latest_backtest()
        if document is None:
            return {
                "available": False, "run_id": run_id,
                "message": "No backtest is exported. Run --backtest-run to create one.",
            }
        aggregate = document.get("aggregate", {})
        config = document.get("config", {})
        composites = [c for c in ("technical_score", "score_v2", "score_v3", "score_v3_challenger")
                      if c in aggregate.get("information_coefficient", {})]
        return {
            "available": True,
            "run_id": run_id,
            "backtest_run_id": document.get("source_run_id") or fallback_from or run_id,
            "fallback_from_run_id": fallback_from,
            "model_version": document.get("model_version"),
            "horizons": list(config.get("forward_horizons_days", {})),
            "quantile_count": config.get("quantiles"),
            "top_n": config.get("top_n", []),
            "coverage": document.get("coverage", {}),
            "fundamental_coverage": document.get("fundamental_coverage"),
            "insider_coverage": document.get("insider_coverage"),
            "composites": composites,
            "information_coefficient": aggregate.get("information_coefficient", {}),
            "quantiles": {c: aggregate.get("quantiles", {}).get(c, {}) for c in composites},
            "top_n_results": {c: aggregate.get("top_n", {}).get(c, {}) for c in composites},
            "compounded": {c: aggregate.get("compounded", {}).get(c, {}) for c in composites},
            "turnover": {c: aggregate.get("turnover", {}).get(c, {}) for c in composites},
            "filter_diagnostics": document.get("filter_diagnostics") or {},
            "limitations": document.get("limitations", []),
        }

    def market_context(self, run_id: str | None = None) -> dict:
        """The market snapshot exported for a run (``--market-context``)."""
        run_id = run_id or self.overview()["latest_run_id"]
        document = self._export_document("market_context", run_id)
        if document is None:
            return {
                "available": False, "run_id": run_id,
                "message": (
                    "No market snapshot for this run. Cohorts frozen from November 2026 "
                    f"record one; for older runs use: python main.py --market-context {run_id}"
                ),
            }
        return {"available": True, "run_id": run_id, **document}

    def forward_tests(self) -> dict:
        """The forward-test scorecard written by ``--scorecard`` and each cycle."""
        from src import scorecard

        path = self.moonshot_store.artifact_directory / "forward_scorecard.json"
        if not path.is_file():
            return {
                "available": False,
                "message": "No scorecard yet. Build it with: python main.py --scorecard",
            }
        with path.open("r", encoding="utf-8") as file:
            card = json.load(file)
        return {
            "available": True,
            **card,
            "labels": scorecard.LABELS,
            "rank_correlations": sorted(scorecard.RANK_CORRELATIONS),
            "counts": sorted(scorecard.COUNTS),
        }

    def large_caps(self, run_id: str | None = None) -> dict:
        """A frozen large-cap cohort's top 25 and, once resolved, its outcomes.

        Uses the selected run's cohort, else the newest one. Outcomes are
        read from the cohort's resolution; the scorecard says whether the
        cohort counts toward the forward test.
        """
        from src import large_cap_cohort as lc
        from src import scorecard

        directory = self.moonshot_store.artifact_directory
        paths = sorted(directory.glob(f"{lc.PREFIX}_*.json"))
        if not paths:
            return {
                "available": False,
                "message": "No large-cap cohort is frozen yet. Each monthly cycle freezes one; "
                "for a past run use: python main.py --freeze-large-caps RUN_ID",
            }
        chosen = None
        if run_id and RUN_ID_PATTERN.fullmatch(str(run_id)):
            chosen = next((path for path in paths if f"_{run_id}_" in path.name), None)
        fallback = chosen is None
        chosen = chosen or paths[-1]
        with chosen.open("r", encoding="utf-8") as file:
            baseline = json.load(file)
        cohort_run = str(baseline.get("run_id"))
        resolution_path = directory / f"baseline_resolution_{lc.KIND}_{cohort_run}.json"
        resolution = None
        if resolution_path.is_file():
            with resolution_path.open("r", encoding="utf-8") as file:
                resolution = json.load(file)
            if resolution.get("baseline_id") != baseline.get("baseline_id"):
                resolution = None
        resolved = {
            str(row.get("ticker")): row.get("horizons") or {}
            for row in (resolution or {}).get("candidates") or []
        }
        horizons = list((resolution or {}).get("eligible_horizons") or [])
        record = scorecard.cohort_record(lc.KIND, baseline, resolution)
        summary = {
            label: scorecard.large_cap_observation(record, label)
            for label in horizons
        }
        rows = []
        for row in lc.top_names(baseline):
            ticker = str(row.get("ticker"))
            inputs = [row.get(name) for name in lc.IMPROVEMENT_INPUTS]
            outcomes = {}
            for label in scorecard.HORIZONS:
                measured = resolved.get(ticker, {}).get(label) or {}
                outcomes[label] = {
                    "status": measured.get("status", "pending"),
                    "excess_return_percent": measured.get("excess_return_percent"),
                    "ticker_return_percent": measured.get("ticker_return_percent"),
                }
            rows.append({
                "rank": row.get("improvement_rank"),
                "ticker": ticker,
                "company_name": row.get("company_name"),
                "sector": row.get("sector"),
                "industry": row.get("industry"),
                "market_cap": row.get("universe_market_cap"),
                "score": row.get(lc.PRIMARY_SCORE),
                "revenue_growth": row.get("pit_revenue_growth_ttm"),
                "revenue_acceleration": row.get("pit_revenue_acceleration"),
                "gross_margin_change": row.get("pit_gross_margin_change"),
                "momentum": row.get("v2_momentum_long"),
                "inputs_present": sum(1 for value in inputs if isinstance(value, (int, float))),
                "inputs_total": len(inputs),
                "score_v3": row.get("score_v3"),
                "v3_excluded": bool(row.get("score_v3_excluded")),
                "v3_rank_in_band": row.get("v3_rank_in_band"),
                "outcomes": outcomes,
            })
        return {
            "available": True,
            "run_id": cohort_run,
            "fallback_from_run_id": run_id if fallback and run_id else None,
            "model_version": baseline.get("model_version"),
            "signal_date": baseline.get("signal_date"),
            "frozen_at": baseline.get("frozen_at"),
            "candidate_count": baseline.get("candidate_count"),
            "counting": self._large_cap_counting(cohort_run),
            "interpretation_warning": baseline.get("interpretation_warning"),
            "horizons": horizons,
            "eligible_at": {
                label: str(value.get("eligible_at"))[:10]
                for label, value in ((baseline["candidates"][0].get("horizons") or {}).items())
            },
            "summary": summary,
            "rows": rows,
        }

    def _large_cap_counting(self, run_id: str) -> dict:
        """Whether the scorecard counts a large-cap cohort, and why not."""
        card = self.forward_tests()
        if not card.get("available"):
            return {"known": False, "note": "No scorecard yet."}
        test = next((t for t in card.get("tests") or [] if t.get("name") == "large_cap"), None)
        if test is None:
            return {"known": False, "note": "The scorecard has no large-cap test."}
        for cohort in test.get("not_counted") or []:
            if cohort.get("run_id") == run_id:
                return {"known": True, "counted": False, "note": cohort.get("reason")}
        if run_id in (test.get("counted_runs") or []):
            return {"known": True, "counted": True, "note": None}
        return {
            "known": False,
            "note": "Not in the scorecard yet; the next monthly cycle or --scorecard adds it.",
        }

    def _latest_backtest(self) -> tuple[str | None, dict | None]:
        directory = self.moonshot_store.artifact_directory
        candidates = sorted(
            path for path in directory.glob("backtest_*.json")
            if "_limit" not in path.stem
        )
        for path in reversed(candidates):
            run_id = path.stem.removeprefix("backtest_")
            if RUN_ID_PATTERN.fullmatch(run_id):
                with path.open("r", encoding="utf-8") as file:
                    return run_id, json.load(file)
        return None, None

    def _queue_row(self, run_id: str, ticker: str) -> dict | None:
        document = self._export_document("research_queue", run_id, required=False)
        if not document:
            return None
        for row in document.get("queue", []):
            if str(row.get("ticker", "")).upper() == ticker:
                return row
        return None

    def _review_set(self, run_id: str | None) -> dict | None:
        """A run's AI reviews, frozen or not, rebuilt only when their files change."""
        from src import ai_review_view

        if not run_id or not RUN_ID_PATTERN.fullmatch(str(run_id)):
            return None
        directory = self.moonshot_store.artifact_directory
        key = ai_review_view.signature(directory, self.ai_review_directory, run_id)
        # One lock: requests arriving together wait for one check of the files instead of repeating it.
        with self._review_lock:
            cached = self._review_cache.get(run_id)
            if cached and cached[0] == key:
                return cached[1]
            try:
                review_set = ai_review_view.load_review_set(directory, self.ai_review_directory, run_id) if key else None
            except (OSError, ValueError, KeyError):
                review_set = None
            self._review_cache[run_id] = (key, review_set)
            return review_set

    def _review_run(self, run_id: str | None) -> tuple[str | None, str | None]:
        """The run whose reviews to show for a snapshot, and why if it is another."""
        from src import ai_review_view

        if run_id and self._review_set(run_id):
            return run_id, None
        original = None
        if run_id and RUN_ID_PATTERN.fullmatch(str(run_id)) and self.database_path.is_file():
            with closing(connect_history_read_only(self.database_path)) as connection:
                found = connection.execute(
                    f"SELECT {COPIED_FROM_SQL} FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
            original = found[0] if found else None
        if original and self._review_set(original):
            return original, "This snapshot is a rescored copy; showing the reviews of the run it was copied from."
        runs = ai_review_view.review_runs(self.moonshot_store.artifact_directory, self.ai_review_directory)
        for candidate in reversed(runs):
            if self._review_set(candidate):
                return candidate, ("No AI review for this snapshot; showing the newest." if run_id else None)
        return None, None

    def ai_review(self, run_id: str | None = None) -> dict:
        """The AI review tab: counts, one line per name in screen order, data problems."""
        from src import ai_review_view

        chosen, note = self._review_run(run_id)
        if chosen is None:
            return {
                "available": False,
                "message": "No AI reviews yet. Prepare a run with python main.py --ai-review-prepare "
                "RUN_ID, then run the /ai-review skill.",
            }
        view = ai_review_view.summary_view(self._review_set(chosen), self._queue_rows(chosen))
        return {"available": True, "fallback_note": note, **view}

    def ai_review_name(self, ticker: str, run_id: str | None = None) -> dict:
        """One company's review, laid out for reading."""
        from src import ai_review_view

        chosen, note = self._review_run(run_id)
        normalized = str(ticker).strip().upper()
        review_set = self._review_set(chosen) if chosen else None
        detail = None
        if review_set:
            detail = ai_review_view.name_view(review_set, normalized, self._queue_row(chosen, normalized))
        if detail is None:
            return {"available": False, "message": f"{normalized} has no AI review in this run."}
        return {"available": True, "fallback_note": note, **detail}

    def _tracker_cohort(self, run_id: str | None) -> tuple[dict | None, list[str]]:
        """The frozen cohort to track (the chosen run, else the newest) and every frozen run."""
        from src import ai_review_view, tracker

        directory = self.moonshot_store.artifact_directory
        runs = tracker.frozen_runs(directory)
        if not runs:
            return None, runs
        chosen = run_id if run_id in runs else runs[0]
        review_set = self._review_set(chosen)
        paths = tracker.baseline_paths(directory, chosen)
        key = (tuple(sorted((str(path), path.stat().st_mtime_ns) for path in paths.values())), id(review_set))
        cached = self._cohort_cache.get(chosen)
        if cached and cached[0] == key:
            return cached[1], runs
        review_names, note = None, None
        if review_set:
            view = ai_review_view.summary_view(review_set, self._queue_rows(chosen))
            review_names = view["names"]
            note = "dry run" if view.get("dry_run") else (None if view.get("frozen") else "not frozen")
        cohort = tracker.build_cohort(directory, chosen, review_names, note)
        self._cohort_cache[chosen] = (key, cohort)
        return cohort, runs

    def tracker(self, run_id: str | None = None) -> dict:
        """Returns since the freeze for the top of a frozen cohort, from stored prices."""
        from src import tracker

        cohort, runs = self._tracker_cohort(run_id)
        if cohort is None:
            return {
                "available": False,
                "message": "No frozen cohort yet. Each monthly cycle freezes one; for a past run use "
                "python main.py --freeze-research-baseline RUN_ID.",
            }
        prices = tracker.load_prices(self.tracker_directory, cohort["run_id"])
        return {"available": True, "runs": runs, **tracker.build_view(cohort, prices)}

    def tracker_refresh(self, run_id: str | None = None) -> dict:
        """Fetch the latest prices for a tracked cohort, then return the view.

        Requests arriving together share one fetch: a refresh within the last
        minute is reused rather than repeated.
        """
        from datetime import datetime, timedelta, timezone
        from src import tracker

        cohort, _ = self._tracker_cohort(run_id)
        if cohort is not None:
            with self._tracker_lock:
                prices = tracker.load_prices(self.tracker_directory, cohort["run_id"])
                last = (prices or {}).get("last_attempt_at") or (prices or {}).get("fetched_at")
                recent = last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < timedelta(minutes=1)
                if not recent:
                    tracker.refresh_prices(self.tracker_directory, cohort, fetch=self.price_fetcher)
        return self.tracker(run_id)

    def tracker_chart(self, ticker: str, run_id: str | None = None, range_key: str | None = None) -> dict:
        """One tracked name as a candle chart, with its screen figures and AI verdict."""
        from src import ai_review_view, tracker

        cohort, _ = self._tracker_cohort(run_id)
        if cohort is None:
            return {"available": False, "message": "No frozen cohort yet."}
        prices = tracker.load_prices(self.tracker_directory, cohort["run_id"])
        view = tracker.chart_view(cohort, prices, ticker, range_key, fetch_bars=self._cached_bars)
        if view is None:
            return {
                "available": False,
                "message": f"{str(ticker).strip().upper()} is not tracked in the cohort frozen with run {cohort['run_id']}.",
            }
        row = self._queue_rows(cohort["run_id"]).get(view["ticker"]) or {}
        view["screen"] = {
            "research_rank": row.get("research_rank"),
            "score_v3": row.get("score_v3"),
            "v3_quintile": row.get("v3_quintile"),
            "screen_status": row.get("screen_status"),
            "market_cap": row.get("pit_market_cap", row.get("market_cap")),
            "figures": [
                {"field": field, "label": ai_review_view.field_label(field), "kind": ai_review_view.field_kind(field),
                 "value": row.get(field)}
                for field in ai_review_view.SCREEN_FIELDS if field in row
            ],
        } if row else None
        return {"available": True, **view}

    def _cached_bars(self, ticker: str, start, interval: str) -> list[dict]:
        """Bars from the fetcher, reused for a few minutes; an empty answer is not kept."""
        import time
        from src import tracker

        minutes = tracker.CHART_CACHE_MINUTES["intraday" if interval in tracker.INTRADAY_INTERVALS else "daily"]
        key = (ticker, start.isoformat(), interval)
        with self._bar_lock:
            now = time.monotonic()
            for stale in [item for item, (stamp, _) in self._bar_cache.items() if now - stamp > minutes * 60]:
                del self._bar_cache[stale]
            cached = self._bar_cache.get(key)
            if cached:
                return cached[1]
            bars = (self.bar_fetcher or tracker.yahoo_bars)(ticker, start, interval) or []
            if bars:
                self._bar_cache[key] = (now, bars)
            return bars

    def _queue_rows(self, run_id: str) -> dict[str, dict]:
        document = self._export_document("research_queue", run_id, required=False) or {}
        return {str(row.get("ticker")): row for row in document.get("queue", [])}

    def _ai_reviews(self, run_id: str | None) -> dict:
        """The run's AI reviews as a note per ticker, frozen or not yet frozen."""
        review_set = self._review_set(run_id)
        if review_set is None:
            return {"available": False, "by_ticker": {}}
        artifact = review_set["artifact"]
        by_ticker = {}
        for entry in artifact.get("names") or []:
            if entry.get("status") == "missing":
                continue
            review = entry.get("review") or {}
            by_ticker[str(entry.get("ticker"))] = {
                "verdict": entry.get("verdict"),
                "status": entry.get("status"),
                "deciding_reason": review.get("deciding_reason"),
            }
        return {
            "available": True,
            "frozen": review_set["frozen"],
            "dry_run": bool(artifact.get("dry_run")),
            "checklist_version": artifact.get("checklist_version"),
            "reviewed": len(by_ticker),
            "report_url": f"/ai-review/{run_id}" if review_set.get("report_available") else None,
            "by_ticker": by_ticker,
        }

    def ai_review_report(self, run_id: str) -> bytes | None:
        """The exported report page for a run, real reviews before a dry run."""
        from src.ai_review_report import report_names

        if not RUN_ID_PATTERN.fullmatch(str(run_id)):
            return None
        for dry_run in (False, True):
            path = self.moonshot_store.artifact_directory / report_names(run_id, dry_run)[0]
            if path.is_file():
                return path.read_bytes()
        return None

    def _export_document(self, prefix: str, run_id: str | None, required: bool = False):
        if not run_id or not RUN_ID_PATTERN.fullmatch(str(run_id)):
            if required:
                raise ValueError("Run ID contains invalid characters.")
            return None
        path = self.moonshot_store.artifact_directory / f"{prefix}_{run_id}.json"
        if not path.is_file():
            return None
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)

    def weekly_report(self) -> dict:
        report = build_weekly_report(self.database_path)
        report = dict(report)
        report.pop("rows", None)
        return report

    def compare_candidates(self, tickers: list[str], run_id: str | None = None) -> dict:
        normalized = list(dict.fromkeys(
            str(ticker).strip().upper() for ticker in tickers if str(ticker).strip()
        ))
        if not 2 <= len(normalized) <= 5:
            raise ValueError("Candidate comparison requires 2 to 5 unique tickers")
        with closing(connect_history_read_only(self.database_path)) as connection:
            if not run_id:
                latest = connection.execute(
                    LATEST_RUN_SQL
                ).fetchone()
                if latest is None:
                    raise ValueError("No indexed runs are available")
                run_id = latest[0]
            payloads = connection.execute(
                "SELECT result_json FROM results WHERE run_id = ? ORDER BY position",
                (run_id,),
            ).fetchall()
            rows = [json.loads(payload) for payload, in payloads]
            lookup = {str(row.get("ticker", "")).upper(): row for row in rows}
            missing = [ticker for ticker in normalized if ticker not in lookup]
            if missing:
                raise ValueError(
                    f"Tickers are not present in indexed run {run_id}: "
                    + ", ".join(missing)
                )
            ranks = _candidate_ranks({str(row.get("ticker")): row for row in rows})
            discovery = score_percentiles(rows, "discovery_score")
            fundamental = score_percentiles(rows, "fundamental_score_normalized")
            discovery_median = _score_median(rows, "discovery_score")
            details = []
            for ticker in normalized:
                row = lookup[ticker]
                candidate = explain_candidate(
                    row, ranks.get(str(row.get("ticker"))),
                    discovery.get(str(row.get("ticker"))),
                    fundamental.get(str(row.get("ticker"))),
                    candidate_count=len(ranks),
                    discovery_median=discovery_median,
                )
                equity = load_price_snapshot(connection, run_id, ticker)
                benchmark_ticker = BENCHMARKS.get(str(row.get("country") or ""))
                benchmark = (
                    load_price_snapshot(connection, run_id, benchmark_ticker)
                    if benchmark_ticker else None
                )
                performance = build_price_performance(equity, benchmark)
                if performance is not None:
                    performance["currency"] = row.get("currency")
                details.append({"candidate": candidate, "performance": performance})
        candidates = []
        for detail in details:
            candidate = detail["candidate"]
            performance = detail["performance"]
            candidates.append({
                "ticker": candidate["ticker"],
                "company_name": candidate["company_name"],
                "status": candidate["status"],
                "rank": candidate["rank"],
                "discovery_score": candidate["scores"]["discovery"],
                "fundamental_score": candidate["scores"]["fundamental"],
                "technical_confidence": candidate["confidence"]["technical"],
                "fundamental_confidence": candidate["confidence"]["fundamental"],
                "technical_factors": _factor_strengths(
                    candidate["technical_factors"]
                ),
                "fundamental_factors": _factor_strengths(
                    candidate["fundamental_factors"]
                ),
                "period_returns": (
                    performance["period_returns"] if performance else {}
                ),
                "price_quality": (
                    performance["data_quality"] if performance else "unavailable"
                ),
                "price_series": (
                    performance["series"]["price"] if performance else []
                ),
                "currency": performance.get("currency") if performance else None,
            })
        return {
            "run_id": run_id,
            "candidate_count": len(candidates),
            "tickers": normalized,
            "candidates": candidates,
            "interpretation_warning": (
                "Comparison fields describe historical signals and data coverage; "
                "they are not recommendations or forecasts."
            ),
        }

    def watchlists(self, run_id: str | None = None) -> dict:
        """Return named watchlists enriched with a two-run change snapshot."""
        watchlists = self.watchlist_store.list_all()
        with closing(connect_history_read_only(self.database_path)) as connection:
            runs = connection.execute(
                f"""SELECT run_id, fingerprint, universe_size, completed_at,
                          {COPIED_FROM_SQL} FROM runs {RUN_ORDER_SQL}"""
            ).fetchall()
            run_ids = [row[0] for row in runs]
            if not run_ids:
                return {
                    "selected_run_id": None, "previous_run_id": None,
                    "comparison_warnings": [], "watchlists": watchlists,
                }
            selected_run_id = run_id or next(
                (row[0] for row in runs if row[4] is None), run_ids[0]
            )
            if selected_run_id not in run_ids:
                raise ValueError(f"Run is not indexed: {selected_run_id}")
            selected_index = run_ids.index(selected_run_id)
            # The run before this one: an original completed earlier, never
            # the selected run's own copy or original.
            previous = next(
                (
                    row for row in runs[selected_index + 1:]
                    if row[4] is None and row[3] != runs[selected_index][3]
                ),
                None,
            )
            previous_run_id = previous[0] if previous else None
            comparison_warnings = _watchlist_warnings(runs[selected_index], previous)
            if not any(watchlist["items"] for watchlist in watchlists):
                return {
                    "selected_run_id": selected_run_id,
                    "previous_run_id": previous_run_id,
                    "comparison_warnings": comparison_warnings,
                    "watchlists": watchlists,
                }
            selected_raw = _load_run(connection, selected_run_id)
            previous_raw = (
                _load_run(connection, previous_run_id) if previous_run_id else {}
            )
        selected = {ticker.upper(): row for ticker, row in selected_raw.items()}
        previous = {ticker.upper(): row for ticker, row in previous_raw.items()}
        selected_ranks = {
            ticker.upper(): rank
            for ticker, rank in _candidate_ranks(selected_raw).items()
        }
        previous_ranks = {
            ticker.upper(): rank
            for ticker, rank in _candidate_ranks(previous_raw).items()
        }
        enriched = []
        for watchlist in watchlists:
            output = {key: value for key, value in watchlist.items() if key != "items"}
            output["items"] = [
                _watchlist_item(
                    item, previous.get(item["ticker"]), selected.get(item["ticker"]),
                    previous_ranks, selected_ranks,
                )
                for item in watchlist["items"]
            ]
            enriched.append(output)
        return {
            "selected_run_id": selected_run_id,
            "previous_run_id": previous_run_id,
            "comparison_warnings": comparison_warnings,
            "watchlists": enriched,
        }

    def sparklines(
        self, run_id: str | None, tickers: list[str], points: int = 40,
    ) -> dict:
        """Return a thinned one-year adjusted close series for up to 120 tickers.

        A ticker with no snapshot, or with an unverified price discontinuity,
        is left out rather than drawn with a misleading line.
        """
        wanted = [
            ticker for ticker in dict.fromkeys(
                str(item).strip().upper() for item in tickers
            ) if ticker
        ][:120]
        series: dict[str, dict] = {}
        if not run_id or not wanted:
            return {"run_id": run_id, "series": series}
        with closing(connect_history_read_only(self.database_path)) as connection:
            for ticker in wanted:
                performance = build_price_performance(
                    load_price_snapshot(connection, run_id, ticker), None
                )
                if performance is None or performance["anomalies"]:
                    continue
                closes = [point["value"] for point in performance["series"]["price"]]
                if len(closes) < 2:
                    continue
                step = max(1, -(-len(closes) // points))
                series[ticker] = {
                    # Thinned from the end so the latest close is always kept.
                    "closes": [round(value, 4) for value in closes[::-1][::step][::-1]],
                    "first": closes[0], "last": closes[-1],
                    "low": min(closes), "high": max(closes),
                    "start_date": performance["start_date"],
                    "end_date": performance["end_date"],
                }
        return {"run_id": run_id, "series": series}

    def company_notes(self) -> dict:
        return {"notes": self.note_store.all(), "statuses": list(NOTE_STATUSES)}

    def set_company_note(self, ticker: str, payload: dict) -> dict:
        entry = self.note_store.set(
            ticker, status=payload.get("status"), tags=payload.get("tags"),
            note=payload.get("note"),
        )
        return {"ticker": str(ticker).strip().upper(), "entry": entry}

    def create_watchlist(self, name: str) -> dict:
        return self.watchlist_store.create(name)

    def delete_watchlist(self, watchlist_id: str) -> None:
        self.watchlist_store.delete(watchlist_id)

    def add_to_watchlist(self, watchlist_id: str, ticker: str) -> dict:
        normalized = str(ticker or "").strip().upper()
        with closing(connect_history_read_only(self.database_path)) as connection:
            exists = connection.execute(
                "SELECT 1 FROM results WHERE ticker = ? COLLATE NOCASE LIMIT 1",
                (normalized,),
            ).fetchone()
        if exists is None:
            raise ValueError(f"Ticker is not present in indexed history: {normalized}")
        return self.watchlist_store.add_item(watchlist_id, normalized)

    def remove_from_watchlist(self, watchlist_id: str, ticker: str) -> None:
        self.watchlist_store.remove_item(watchlist_id, ticker)

    def moonshot_candidates(self, run_id: str, **filters) -> dict:
        """Return a bounded read-only Moonshot terminal view."""
        return self.moonshot_store.candidates(run_id, **filters)

    def moonshot_candidate(self, run_id: str, ticker: str) -> dict:
        """Return one candidate's Moonshot factors and scenario sensitivity."""
        return self.moonshot_store.candidate(run_id, ticker)


def create_dashboard_server(
    database_path: Path,
    port: int = 8765,
    host: str = "127.0.0.1",
    watchlist_path: Path | None = None,
    moonshot_directory: Path | None = None,
    ai_review_directory: Path | None = None,
    tracker_directory: Path | None = None,
    price_fetcher=None,
    bar_fetcher=None,
) -> ThreadingHTTPServer:
    """Create a loopback-only dashboard server without starting its loop."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("dashboard port must be between 0 and 65535")
    store = DashboardStore(
        database_path, watchlist_path, moonshot_directory, ai_review_directory=ai_review_directory,
        tracker_directory=tracker_directory, price_fetcher=price_fetcher, bar_fetcher=bar_fetcher,
    )
    store.overview()
    html = DASHBOARD_HTML.read_bytes()
    # Fonts ship with the page so the dashboard never calls out to the network.
    fonts = {
        path.name: path.read_bytes()
        for path in sorted((DASHBOARD_HTML.parent / "fonts").glob("*.woff2"))
    }
    # So does the chart library (TradingView Lightweight Charts, Apache 2.0).
    scripts = {"lightweight-charts.js": (DASHBOARD_HTML.parent / "vendor" / "lightweight-charts.standalone.production.js").read_bytes()}

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - required by BaseHTTPRequestHandler
            try:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if parsed.path in ("/", "/index.html"):
                    self._send(200, html, "text/html; charset=utf-8")
                elif parsed.path.startswith("/assets/fonts/"):
                    font = fonts.get(parsed.path.removeprefix("/assets/fonts/"))
                    if font is None:
                        self._json(404, {"error": "not_found"})
                    else:
                        self._send(200, font, "font/woff2")
                elif parsed.path.startswith("/assets/vendor/"):
                    script = scripts.get(parsed.path.removeprefix("/assets/vendor/"))
                    if script is None:
                        self._json(404, {"error": "not_found"})
                    else:
                        self._send(200, script, "text/javascript; charset=utf-8")
                elif parsed.path.startswith("/ai-review/"):
                    page = store.ai_review_report(unquote(parsed.path.removeprefix("/ai-review/")))
                    if page is None:
                        self._json(404, {"error": "not_found"})
                    else:
                        self._send(200, page, "text/html; charset=utf-8")
                elif parsed.path == "/api/overview":
                    self._json(200, store.overview())
                elif parsed.path == "/api/candidates":
                    self._json(200, store.candidates(
                        run_id=_one(query, "run_id"),
                        status=_one(query, "status", "OK"),
                        country=_one(query, "country"),
                        search=_one(query, "search"),
                        limit=int(_one(query, "limit", "100")),
                    ))
                elif parsed.path.startswith("/api/ticker/"):
                    ticker = unquote(parsed.path.removeprefix("/api/ticker/"))
                    self._json(200, store.ticker_history(ticker))
                elif parsed.path.startswith("/api/candidate/"):
                    ticker = unquote(parsed.path.removeprefix("/api/candidate/"))
                    self._json(200, store.candidate_detail(
                        ticker, run_id=_one(query, "run_id")
                    ))
                elif parsed.path == "/api/research-queue":
                    self._json(200, store.research_queue(
                        run_id=_one(query, "run_id"),
                        basis=_one(query, "basis"),
                        country=_one(query, "country"),
                        sector=_one(query, "sector"),
                        search=_one(query, "search"),
                        hide_excluded=_one(query, "hide_excluded", "0") == "1",
                        limit=int(_one(query, "limit", "100")),
                        screen=_one(query, "screen"),
                        sort=_one(query, "sort"),
                    ))
                elif parsed.path == "/api/evidence":
                    self._json(200, store.evidence(run_id=_one(query, "run_id")))
                elif parsed.path == "/api/market":
                    self._json(200, store.market_context(run_id=_one(query, "run_id")))
                elif parsed.path == "/api/forward-tests":
                    self._json(200, store.forward_tests())
                elif parsed.path == "/api/ai-review":
                    self._json(200, store.ai_review(run_id=_one(query, "run_id")))
                elif parsed.path.startswith("/api/ai-review/"):
                    ticker = unquote(parsed.path.removeprefix("/api/ai-review/"))
                    self._json(200, store.ai_review_name(ticker, run_id=_one(query, "run_id")))
                elif parsed.path == "/api/tracker/chart":
                    self._json(200, store.tracker_chart(
                        _one(query, "ticker", ""), run_id=_one(query, "run_id"), range_key=_one(query, "range"),
                    ))
                elif parsed.path == "/api/tracker":
                    self._json(200, store.tracker(run_id=_one(query, "run_id")))
                elif parsed.path == "/api/large-caps":
                    self._json(200, store.large_caps(run_id=_one(query, "run_id")))
                elif parsed.path == "/api/weekly":
                    self._json(200, store.weekly_report())
                elif parsed.path == "/api/compare":
                    tickers = (_one(query, "tickers", "")).split(",")
                    self._json(200, store.compare_candidates(
                        tickers, run_id=_one(query, "run_id")
                    ))
                elif parsed.path == "/api/sparklines":
                    self._json(200, store.sparklines(
                        _one(query, "run_id"),
                        (_one(query, "tickers") or "").split(","),
                    ))
                elif parsed.path == "/api/notes":
                    self._json(200, store.company_notes())
                elif parsed.path == "/api/watchlists":
                    self._json(200, store.watchlists(
                        run_id=_one(query, "run_id")
                    ))
                elif parsed.path == "/api/moonshot":
                    self._json(200, store.moonshot_candidates(
                        run_id=_one(query, "run_id"),
                        classification=_one(query, "classification", "selected"),
                        country=_one(query, "country"),
                        size_tier=_one(query, "size_tier"),
                        search=_one(query, "search"),
                        limit=int(_one(query, "limit", "100")),
                    ))
                elif parsed.path.startswith("/api/moonshot/candidate/"):
                    ticker = unquote(
                        parsed.path.removeprefix("/api/moonshot/candidate/")
                    )
                    self._json(200, store.moonshot_candidate(
                        run_id=_one(query, "run_id"), ticker=ticker,
                    ))
                else:
                    self._json(404, {"error": "not_found"})
            except (FileNotFoundError, OSError, ValueError) as error:
                self._json(400, {"error": str(error)})
            except Exception:
                self._json(500, {"error": "internal_server_error"})

        def do_POST(self):  # noqa: N802 - required by BaseHTTPRequestHandler
            try:
                path = unquote(urlparse(self.path).path)
                payload = self._body()
                parts = [part for part in path.split("/") if part]
                if parts == ["api", "watchlists"]:
                    self._json(201, store.create_watchlist(payload.get("name")))
                elif parts == ["api", "tracker", "refresh"]:
                    self._json(200, store.tracker_refresh(run_id=payload.get("run_id")))
                elif len(parts) == 3 and parts[:2] == ["api", "notes"]:
                    self._json(200, store.set_company_note(parts[2], payload))
                elif len(parts) == 4 and parts[:2] == ["api", "watchlists"] and parts[3] == "items":
                    self._json(201, store.add_to_watchlist(
                        parts[2], payload.get("ticker")
                    ))
                else:
                    self._json(404, {"error": "not_found"})
            except (FileNotFoundError, OSError, ValueError) as error:
                self._json(400, {"error": str(error)})
            except Exception:
                self._json(500, {"error": "internal_server_error"})

        def do_DELETE(self):  # noqa: N802 - required by BaseHTTPRequestHandler
            try:
                parts = [
                    part for part in unquote(urlparse(self.path).path).split("/")
                    if part
                ]
                if len(parts) == 3 and parts[:2] == ["api", "watchlists"]:
                    store.delete_watchlist(parts[2])
                elif len(parts) == 5 and parts[:2] == ["api", "watchlists"] and parts[3] == "items":
                    store.remove_from_watchlist(parts[2], parts[4])
                else:
                    self._json(404, {"error": "not_found"})
                    return
                self._json(200, {"status": "deleted"})
            except (FileNotFoundError, OSError, ValueError) as error:
                self._json(400, {"error": str(error)})
            except Exception:
                self._json(500, {"error": "internal_server_error"})

        def _json(self, status, payload):
            self._send(
                status,
                json.dumps(payload, sort_keys=True).encode("utf-8"),
                "application/json; charset=utf-8",
            )

        def _body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as error:
                raise ValueError("Invalid request body length") from error
            if not 1 <= length <= 16_384:
                raise ValueError("JSON request body must contain 1 to 16384 bytes")
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValueError("Request body must be valid JSON") from error
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object")
            return payload

        def _send(self, status, payload, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    return ThreadingHTTPServer((host, port), DashboardHandler)


def run_dashboard(
    database_path: Path,
    port: int = 8765,
    moonshot_directory: Path | None = None,
    ai_review_directory: Path | None = None,
) -> None:
    """Serve the dashboard on loopback until interrupted."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("dashboard port must be between 1 and 65535")
    server = create_dashboard_server(
        database_path, port=port, moonshot_directory=moonshot_directory,
        ai_review_directory=ai_review_directory,
    )
    print(f"Discovery Engine dashboard: http://127.0.0.1:{port}")
    print("Indexed history is read-only; watchlist edits stay local. The Since frozen tab fetches")
    print("prices from Yahoo Finance only while it or its chart view is open. Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()


QUEUE_SORTS = {
    "queue": lambda row: (row.get("research_rank") or 0,),
    "insider": lambda row: (-(row.get("ins_purchase_count_long") or 0), row.get("research_rank") or 0),
    "liquidity": lambda row: (-(row.get("average_dollar_volume_30d") or 0), row.get("research_rank") or 0),
    "name": lambda row: (str(row.get("company_name") or row.get("ticker") or "").upper(),),
}


def _sorted_queue(rows: list[dict], sort: str | None) -> list[dict]:
    key = QUEUE_SORTS.get((sort or "queue").strip(), QUEUE_SORTS["queue"])
    return sorted(rows, key=key)


def _one(query: dict, name: str, default=None):
    values = query.get(name)
    return values[0] if values else default


def _factor_strengths(factors: list[dict]) -> dict[str, dict]:
    return {
        factor["name"]: {
            "label": factor["label"],
            "points": factor["points"],
            "max_points": factor["max_points"],
            "percent": round(
                factor["points"] / factor["max_points"] * 100, 2
            ) if factor["points"] is not None and factor["max_points"] else None,
            "data_quality": factor["data_quality"],
        }
        for factor in factors
        if factor.get("applicable")
    }


def _watchlist_item(item, previous, selected, previous_ranks, selected_ranks):
    ticker = item["ticker"]
    if previous is None and selected is None:
        comparison = {
            "new_status": None, "old_status": None,
            "new_rank": None, "old_rank": None, "rank_change": None,
            "new_discovery_score": None, "old_discovery_score": None,
            "score_change": None, "presence": "absent",
            "change_types": ["absent"],
        }
    else:
        comparison = _compare_ticker(
            ticker, previous, selected, previous_ranks, selected_ranks
        )
    current = selected or {}
    prior = previous or {}
    return {
        **item,
        "company_name": current.get("company_name") or prior.get("company_name"),
        "country": current.get("country") or prior.get("country"),
        "current_status": comparison["new_status"],
        "previous_status": comparison["old_status"],
        "current_rank": comparison["new_rank"],
        "previous_rank": comparison["old_rank"],
        "rank_change": comparison["rank_change"],
        "current_score": comparison["new_discovery_score"],
        "previous_score": comparison["old_discovery_score"],
        "score_change": comparison["score_change"],
        "presence": comparison["presence"],
        "change_types": comparison["change_types"],
    }


def _watchlist_warnings(selected_run, previous_run):
    if previous_run is None:
        return []
    warnings = []
    if selected_run[1] != previous_run[1]:
        warnings.append(
            "Run fingerprints differ; changes may include configuration effects."
        )
    if selected_run[2] != previous_run[2]:
        warnings.append(
            "Universe sizes differ; presence and rank changes may not be directly comparable."
        )
    return warnings


def _score_median(rows, field):
    values = sorted(
        float(row[field]) for row in rows
        if row.get("status") == "OK" and isinstance(row.get(field), (int, float))
        and not isinstance(row.get(field), bool)
    )
    if not values:
        return None
    middle = len(values) // 2
    value = (
        values[middle] if len(values) % 2
        else (values[middle - 1] + values[middle]) / 2
    )
    return round(value, 2)
