"""Since-frozen tracker: how each frozen cohort's names have moved since the freeze.

The forward tests only report at fixed horizons (1M, 3M, 6M, 1Y), so between
monthly runs nothing shows how the picks are doing. This module fills that
gap for viewing only. It prices the top of each frozen cohort from Yahoo's
free daily data and measures every name from its freeze-date close.

It measures the same way the forward test does: the entry is the adjusted
close on or before the cohort's date, both prices come from one series, and
each name is set against its own benchmark (SPY, or XIU.TO for Canadian
listings). The numbers here preview what the 1M, 3M and 6M results will say;
they never feed them, and a few weeks of small-cap prices are mostly noise.
The forward tests decide nothing before 12 counted cohorts reach 6M, and
nothing here may change a cohort, a score or a rule.

During market hours the latest price is today's bar so far, typically
delayed about 15 minutes.

The chart view (``chart_view``) draws one tracked name as candles over a
chosen range, with its benchmark rebased to the freeze-date close. Its bars
are fetched on request and never stored.
"""

from __future__ import annotations

from bisect import bisect_right
import csv
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import statistics
import tempfile
from typing import Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

TRACKER_VERSION = "tracker-v1"
# The forward test's own staleness tolerance: an entry close may be up to this
# many days before the cohort's date (a weekend or holiday freeze).
ENTRY_TOLERANCE_DAYS = 10
# Fetched from this many days before the freeze, so the entry close is covered.
LOOKBACK_DAYS = 14
# A name whose last close trails the market's by more than this has probably
# stopped trading (halted, delisted or acquired); it is flagged, not dropped.
STALE_AFTER_DAYS = 5
# The dashboard refreshes prices when they are older than this.
REFRESH_AFTER_MINUTES = 15
MARKET_TICKERS = ("SPY", "IWM")
CANADIAN_BENCHMARK = "XIU.TO"
BENCHMARK_LABELS = {
    "SPY": "S&P 500 (SPY)",
    "IWM": "Russell 2000 small caps (IWM)",
    CANADIAN_BENCHMARK: "TSX 60 (XIU.TO)",
}
CANADIAN_SUFFIXES = (".TO", ".V", ".CN", ".NE")
NEW_YORK = ZoneInfo("America/New_York")

# AI review states grouped for the returns-by-verdict split.
KEPT_STATES = ("clear", "caution")
VERDICT_GROUPS = (
    ("kept", "Clear or caution", KEPT_STATES),
    ("avoid", "Avoid", ("avoid",)),
    ("no_verdict", "No verdict", ("not_reviewed", "not_prepared", "awaiting", "failed")),
)

# Yahoo exchange codes to TradingView prefixes, for the watchlist export.
TRADINGVIEW_EXCHANGES = {
    "NYQ": "NYSE", "NYS": "NYSE",
    "NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NAS": "NASDAQ",
    "ASE": "AMEX", "PCX": "AMEX",
    "BTS": "CBOE",
    "TOR": "TSX", "VAN": "TSXV", "CNQ": "CSE", "NEO": "NEO",
}
TRADINGVIEW_SUFFIXES = {".TO": "TSX", ".V": "TSXV", ".CN": "CSE", ".NE": "NEO"}
TRADINGVIEW_BENCHMARKS = {"SPY": "AMEX:SPY", "IWM": "AMEX:IWM", CANADIAN_BENCHMARK: "TSX:XIU"}

Closes = list[tuple[str, float]]
Fetcher = Callable[[list[str], date], dict[str, Closes]]

# The chart view's ranges: (Yahoo bar interval, calendar days shown, label).
# Yahoo keeps 5- and 30-minute bars for about 60 days, so intraday ranges stay
# short. "frozen" spans the freeze with context either side.
CHART_RANGES = {
    "5d": ("5m", 7, "5 days"),
    "1mo": ("30m", 31, "1 month"),
    "frozen": ("1d", 183, "Since frozen"),
    "1y": ("1d", 366, "1 year"),
    "5y": ("1wk", 1827, "5 years"),
}
DEFAULT_CHART_RANGE = "frozen"
INTRADAY_INTERVALS = ("5m", "30m")
# "Since frozen" starts this many days before the freeze, and shows at least
# its usual 183 days.
FROZEN_CONTEXT_DAYS = 60
# Moving averages on daily bars; enough history before the range is fetched
# that the 200-day line runs from the first bar shown.
AVERAGE_WINDOWS = (50, 200)
AVERAGE_WARMUP_DAYS = 300
# Bars are reused for this long before Yahoo is asked again.
CHART_CACHE_MINUTES = {"intraday": 5, "daily": 15}
Bar = dict
BarFetcher = Callable[[str, date, str], list[Bar]]


# ---------------------------------------------------------------- cohorts

def frozen_runs(output_directory: Path) -> list[str]:
    """Runs with a frozen research or large-cap cohort, newest first."""
    output_directory = Path(output_directory)
    runs = set()
    for prefix in ("research_forward_baseline", "large_cap_forward_baseline"):
        for path in output_directory.glob(f"{prefix}_*.json"):
            parts = path.stem.removeprefix(f"{prefix}_").split("_")
            if parts and parts[0]:
                runs.add(parts[0])
    return sorted(runs, reverse=True)


def baseline_paths(output_directory: Path, run_id: str) -> dict[str, Path]:
    """The run's frozen research and large-cap baseline files, where they exist."""
    output_directory = Path(output_directory)
    found = {}
    for kind, prefix in (("research", "research_forward_baseline"), ("large_cap", "large_cap_forward_baseline")):
        matches = sorted(output_directory.glob(f"{prefix}_{run_id}_*.json"))
        if matches:
            found[kind] = matches[-1]
    return found


def build_cohort(
    output_directory: Path,
    run_id: str,
    review_names: list[dict] | None = None,
    review_note: str | None = None,
) -> dict | None:
    """The names to track for one frozen run, in their frozen order.

    ``review_names`` are the AI review tab's rows for the run (ticker, state,
    position). When given, the screen group is exactly the reviewed names;
    otherwise it is the screen's frozen top 25. ``review_note`` labels a
    review set that is a dry run or not frozen yet.
    """
    paths = baseline_paths(output_directory, run_id)
    if not paths:
        return None
    exchanges = _exchanges(Path(output_directory), run_id)
    groups = []
    research = _read_json(paths["research"]) if "research" in paths else None
    if research:
        rows = {str(row["ticker"]): row for row in research.get("candidates") or []}
        if review_names:
            names = [
                _name(rows.get(str(item["ticker"])) or {}, item, exchanges, item.get("position"), item.get("state"))
                for item in review_names
            ]
            label = f"Top {len(names)} of the v3 screen · AI-reviewed" + (f" ({review_note})" if review_note else "")
        else:
            top = sorted(
                (row for row in rows.values() if row.get("classification") == "queue_top_n"),
                key=lambda row: row.get("research_rank") or 0,
            )
            names = [_name(row, row, exchanges, row.get("research_rank")) for row in top]
            label = f"Top {len(names)} of the v3 screen"
        groups.append(_group("screen", label, research, names))
    if "large_cap" in paths:
        large = _read_json(paths["large_cap"])
        top = sorted(
            (row for row in large.get("candidates") or [] if row.get("classification") == "improvement_top_25"),
            key=lambda row: row.get("improvement_rank") or 0,
        )
        names = [_name(row, row, exchanges, row.get("improvement_rank")) for row in top]
        groups.append(_group("large_cap", f"Large-cap top {len(names)}", large, names))
    groups = [group for group in groups if group["names"]]
    if not groups:
        return None
    return {"run_id": run_id, "groups": groups}


def _group(key: str, label: str, baseline: dict, names: list[dict]) -> dict:
    horizons = ((baseline.get("candidates") or [{}])[0].get("horizons")) or {}
    return {
        "key": key,
        "label": label,
        "model_version": baseline.get("model_version"),
        "as_of": _utc_date(baseline["baseline_as_of"]).isoformat(),
        "results_due": {label: str(value.get("eligible_at"))[:10] for label, value in sorted(horizons.items())},
        "names": names,
    }


def _name(row: dict, item: dict, exchanges: dict[str, str], position, state: str | None = None) -> dict:
    ticker = str(item.get("ticker") or row.get("ticker"))
    return {
        "ticker": ticker,
        "company_name": row.get("company_name") or item.get("company_name"),
        "sector": row.get("sector") or item.get("sector"),
        "position": position,
        "benchmark": str(row.get("benchmark") or default_benchmark(ticker)),
        "exchange": exchanges.get(ticker),
        "state": state,
        "deciding_reason": item.get("deciding_reason") if state else None,
    }


def default_benchmark(ticker: str) -> str:
    return CANADIAN_BENCHMARK if ticker.upper().endswith(CANADIAN_SUFFIXES) else "SPY"


def _exchanges(output_directory: Path, run_id: str) -> dict[str, str]:
    """Yahoo exchange codes from the run's score export, for TradingView symbols."""
    path = output_directory / f"discovery_scores_{run_id}.csv"
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8", newline="") as file:
        return {
            row["ticker"]: row["exchange"]
            for row in csv.DictReader(file)
            if row.get("ticker") and row.get("exchange")
        }


def tracked_tickers(cohort: dict) -> list[str]:
    """Every name, every benchmark and the market references, once each."""
    tickers = [name["ticker"] for group in cohort["groups"] for name in group["names"]]
    tickers += [name["benchmark"] for group in cohort["groups"] for name in group["names"]]
    tickers += list(MARKET_TICKERS)
    return list(dict.fromkeys(tickers))


# ---------------------------------------------------------------- prices

def prices_path(tracker_directory: Path, run_id: str) -> Path:
    return Path(tracker_directory) / f"{run_id}.json"


def load_prices(tracker_directory: Path, run_id: str) -> dict | None:
    path = prices_path(tracker_directory, run_id)
    if not path.is_file():
        return None
    try:
        document = _read_json(path)
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) and document.get("run_id") == run_id else None


def refresh_prices(
    tracker_directory: Path,
    cohort: dict,
    fetch: Fetcher | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict:
    """Fetch closes since the freeze for every tracked ticker and store them.

    A ticker the provider returns nothing for keeps its previously stored
    series and is listed as failed, so one bad fetch never blanks the page.
    """
    fetch = fetch or yahoo_closes
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    tickers = tracked_tickers(cohort)
    start = min(date.fromisoformat(group["as_of"]) for group in cohort["groups"]) - timedelta(days=LOOKBACK_DAYS)
    fetched = fetch(tickers, start) or {}
    previous = load_prices(tracker_directory, cohort["run_id"]) or {}
    old_series = previous.get("series") or {}
    series, failed = {}, []
    for ticker in tickers:
        closes = _clean(fetched.get(ticker))
        if closes:
            series[ticker] = closes
            continue
        failed.append(ticker)
        if _clean(old_series.get(ticker)):
            series[ticker] = _clean(old_series[ticker])
    document = {
        "version": TRACKER_VERSION,
        "run_id": cohort["run_id"],
        "fetched_at": now.isoformat(),
        "start": start.isoformat(),
        "source": "Yahoo Finance daily bars, adjusted for splits and dividends",
        "failed": failed,
        "series": series,
    }
    if not any(fetched.get(ticker) for ticker in tickers):
        # Nothing came back at all: the provider is down or the network is.
        document["fetched_at"] = previous.get("fetched_at")
        document["last_attempt_at"] = now.isoformat()
        document["error"] = "The price provider returned nothing; showing the last stored prices."
    _atomic_json(prices_path(tracker_directory, cohort["run_id"]), document)
    return document


def yahoo_closes(tickers: list[str], start: date) -> dict[str, Closes]:
    """Adjusted daily closes from Yahoo, one batch request plus one retry."""
    import yfinance as yf

    result: dict[str, Closes] = {}
    wanted = list(dict.fromkeys(tickers))
    for _ in range(2):
        missing = [ticker for ticker in wanted if ticker not in result]
        if not missing:
            break
        try:
            frame = yf.download(
                missing, start=start.isoformat(), interval="1d", auto_adjust=True,
                progress=False, group_by="ticker", threads=True, multi_level_index=True,
            )
        except Exception:  # noqa: BLE001 - the provider raises many kinds; a failed fetch keeps old prices
            continue
        if frame is None or frame.empty:
            continue
        top_level = set(frame.columns.get_level_values(0))
        for ticker in missing:
            if ticker not in top_level or "Close" not in frame[ticker]:
                continue
            closes = frame[ticker]["Close"]
            points = [
                (index.date().isoformat(), float(value))
                for index, value in closes.items()
                if value == value and float(value) > 0
            ]
            if points:
                result[ticker] = points
    return result


def _clean(points) -> Closes:
    cleaned = {}
    for point in points or []:
        try:
            day, close = str(point[0])[:10], float(point[1])
            date.fromisoformat(day)
        except (TypeError, ValueError, IndexError):
            continue
        if close > 0 and close == close:
            cleaned[day] = round(close, 6)
    return sorted(cleaned.items())


def refresh_due(prices: dict | None, now: datetime | None = None) -> bool:
    if not prices or not prices.get("fetched_at"):
        return True
    now = now or datetime.now(timezone.utc)
    last = prices.get("last_attempt_at") or prices["fetched_at"]
    return now - datetime.fromisoformat(last) > timedelta(minutes=REFRESH_AFTER_MINUTES)


# ---------------------------------------------------------------- view

def build_view(cohort: dict, prices: dict | None, now: datetime | None = None) -> dict:
    """Returns since the freeze for every tracked name, per group and overall."""
    now = now or datetime.now(timezone.utc)
    series = {ticker: [tuple(point) for point in points] for ticker, points in ((prices or {}).get("series") or {}).items()}
    market = series.get("SPY") or []
    market_last = market[-1][0] if market else None
    groups = [_group_view(group, series, market_last) for group in cohort["groups"]]
    return {
        "run_id": cohort["run_id"],
        "version": TRACKER_VERSION,
        "fetched_at": (prices or {}).get("fetched_at"),
        "last_attempt_at": (prices or {}).get("last_attempt_at"),
        "error": (prices or {}).get("error"),
        "failed": (prices or {}).get("failed") or [],
        "has_prices": bool(series),
        "refresh_due": refresh_due(prices, now),
        "market_date": market_last,
        "intraday": _intraday(prices, market_last),
        "benchmark_labels": BENCHMARK_LABELS,
        "groups": groups,
        "tradingview": tradingview_watchlist(groups),
        "yahoo_tickers": ",".join(dict.fromkeys(row["ticker"] for group in groups for row in group["rows"])),
    }


def _group_view(group: dict, series: dict[str, list], market_last: str | None) -> dict:
    anchor = date.fromisoformat(group["as_of"])
    rows = [_row(name, series, anchor, market_last) for name in group["names"]]
    measured = [row for row in rows if row["return_percent"] is not None]
    benchmarks = sorted({row["benchmark"] for row in rows} | set(MARKET_TICKERS))
    paths = {ticker: _path(series.get(ticker), anchor) for ticker in benchmarks}
    references = {
        ticker: (path[-1]["value"] if path else None)
        for ticker, path in paths.items()
    }
    view = {
        "key": group["key"],
        "label": group["label"],
        "model_version": group["model_version"],
        "as_of": group["as_of"],
        "results_due": group["results_due"],
        "next_result": _next_result(group["results_due"], market_last),
        "trading_days": sum(1 for day, _ in series.get("SPY") or [] if day > group["as_of"]),
        "summary": _summary(rows),
        "references": references,
        "benchmark_paths": paths,
        "cohort_path": _average_path(measured, series, anchor),
        "rows": rows,
        "verdicts": _verdicts(rows) if any(row["state"] for row in rows) else [],
    }
    return view


def _row(name: dict, series: dict[str, list], anchor: date, market_last: str | None) -> dict:
    row = {**name, "tradingview": tradingview_symbol(name["ticker"], name.get("exchange"))}
    row.update({
        "status": "no_prices", "entry_date": None, "entry_close": None, "last_date": None,
        "last_close": None, "day_change_percent": None, "return_percent": None,
        "benchmark_return_percent": None, "excess_percent": None, "path": [],
    })
    closes = series.get(name["ticker"])
    if not closes:
        return row
    entry = _close_on_or_before(closes, anchor)
    if entry is None:
        row["status"] = "no_entry_price"
        return row
    last = closes[-1]
    after = [point for point in closes if point[0] >= entry[0]]
    previous = closes[-2] if len(closes) > 1 else None
    row.update({
        "status": "tracking",
        "entry_date": entry[0],
        "entry_close": entry[1],
        "last_date": last[0],
        "last_close": last[1],
        "day_change_percent": _percent(last[1], previous[1]) if previous and previous[0] >= entry[0] else None,
        "return_percent": _percent(last[1], entry[1]),
        "path": [{"date": day, "value": _percent(close, entry[1])} for day, close in after],
    })
    benchmark = series.get(name["benchmark"])
    bench_entry = _close_on_or_before(benchmark, anchor) if benchmark else None
    bench_last = _close_on_or_before(benchmark, date.fromisoformat(last[0])) if benchmark else None
    if bench_entry and bench_last:
        row["benchmark_return_percent"] = _percent(bench_last[1], bench_entry[1])
        row["excess_percent"] = round(row["return_percent"] - row["benchmark_return_percent"], 2)
    if market_last and (date.fromisoformat(market_last) - date.fromisoformat(last[0])).days > STALE_AFTER_DAYS:
        row["status"] = "stopped"
    return row


def _summary(rows: list[dict]) -> dict:
    measured = [row for row in rows if row["return_percent"] is not None]
    excess = [row["excess_percent"] for row in measured if row["excess_percent"] is not None]
    returns = [row["return_percent"] for row in measured]
    ordered = sorted(measured, key=lambda row: row["return_percent"])
    return {
        "names": len(rows),
        "measured": len(measured),
        "missing": [row["ticker"] for row in rows if row["status"] in ("no_prices", "no_entry_price")],
        "stopped": [row["ticker"] for row in rows if row["status"] == "stopped"],
        "mean_return": _mean(returns),
        "median_return": _median(returns),
        "mean_excess": _mean(excess),
        "median_excess": _median(excess),
        "beating_benchmark": sum(1 for value in excess if value > 0),
        "with_benchmark": len(excess),
        "up": sum(1 for value in returns if value > 0),
        "best": [{"ticker": row["ticker"], "return_percent": row["return_percent"]} for row in ordered[::-1][:3]],
        "worst": [{"ticker": row["ticker"], "return_percent": row["return_percent"]} for row in ordered[:3]],
    }


def _verdicts(rows: list[dict]) -> list[dict]:
    """Since-freeze returns split by AI verdict: a preview of the review-veto test."""
    result = []
    for key, label, states in VERDICT_GROUPS:
        members = [row for row in rows if row["state"] in states]
        summary = _summary(members)
        result.append({
            "key": key, "label": label, "states": list(states), "names": len(members),
            "measured": summary["measured"], "mean_return": summary["mean_return"],
            "median_return": summary["median_return"], "mean_excess": summary["mean_excess"],
            "median_excess": summary["median_excess"], "beating_benchmark": summary["beating_benchmark"],
            "with_benchmark": summary["with_benchmark"],
        })
    return result


def _path(closes: list | None, anchor: date) -> list[dict]:
    if not closes:
        return []
    entry = _close_on_or_before(closes, anchor)
    if entry is None:
        return []
    return [{"date": day, "value": _percent(close, entry[1])} for day, close in closes if day >= entry[0]]


def _average_path(measured: list[dict], series: dict[str, list], anchor: date) -> list[dict]:
    """The equal-weight cohort, bought at each entry close and held.

    Uses the U.S. market's trading days; a name with no close on a day (a
    Canadian holiday, or a stopped listing) carries its last close forward.
    """
    calendar = [day for day, _ in series.get("SPY") or [] if day >= anchor.isoformat()]
    if not measured or not calendar:
        return []
    # One forward walk per name: each holds the latest close on or before the day.
    walks = [
        {"closes": [point for point in series[row["ticker"]] if point[0] >= row["entry_date"]],
         "index": -1, "entry": row["entry_close"]}
        for row in measured
    ]
    path = []
    for day in calendar:
        values = []
        for walk in walks:
            closes = walk["closes"]
            while walk["index"] + 1 < len(closes) and closes[walk["index"] + 1][0] <= day:
                walk["index"] += 1
            close = closes[walk["index"]][1] if walk["index"] >= 0 else walk["entry"]
            values.append((close / walk["entry"] - 1.0) * 100.0)
        path.append({"date": day, "value": round(statistics.fmean(values), 2)})
    return path


def _next_result(results_due: dict, market_last: str | None) -> dict | None:
    today = market_last or date.today().isoformat()
    upcoming = sorted((day, label) for label, day in results_due.items() if day > today)
    return {"horizon": upcoming[0][1], "date": upcoming[0][0]} if upcoming else None


def _intraday(prices: dict | None, market_last: str | None) -> bool:
    """Whether the latest price is today's bar while U.S. markets are still open."""
    if not prices or not prices.get("fetched_at") or not market_last:
        return False
    fetched = datetime.fromisoformat(prices["fetched_at"]).astimezone(NEW_YORK)
    return fetched.date().isoformat() == market_last and (fetched.hour, fetched.minute) < (16, 0)


# ---------------------------------------------------------------- chart

def chart_view(
    cohort: dict,
    prices: dict | None,
    ticker: str,
    range_key: str | None,
    fetch_bars: BarFetcher | None = None,
    now: datetime | None = None,
) -> dict | None:
    """One tracked name as candles, with its benchmark, averages and freeze.

    The benchmark is drawn as a line rebased to the name's own close at the
    freeze (or at the first bar, for a range that does not reach the freeze),
    so the gap between the candles and the line is the name's return against
    its benchmark since that point. Viewing only: nothing here is stored or
    feeds a forward test.
    """
    now = now or datetime.now(timezone.utc)
    fetch_bars = fetch_bars or yahoo_bars
    wanted = str(ticker).strip().upper()
    view = build_view(cohort, prices, now)
    group = row = None
    for candidate in view["groups"]:
        row = next((item for item in candidate["rows"] if item["ticker"].upper() == wanted), None)
        if row:
            group = candidate
            break
    if row is None:
        return None
    key = range_key if range_key in CHART_RANGES else DEFAULT_CHART_RANGE
    interval, span, _ = CHART_RANGES[key]
    intraday = interval in INTRADAY_INTERVALS
    today = now.astimezone(NEW_YORK).date()
    freeze = date.fromisoformat(group["as_of"])
    start = today - timedelta(days=span)
    if key == DEFAULT_CHART_RANGE:
        start = min(start, freeze - timedelta(days=FROZEN_CONTEXT_DAYS))
    fetch_start = start - timedelta(days=AVERAGE_WARMUP_DAYS) if interval == "1d" else start

    bars = _clean_bars(fetch_bars(row["ticker"], fetch_start, interval))
    benchmark = _clean_bars(fetch_bars(row["benchmark"], fetch_start, interval)) if row["benchmark"] != row["ticker"] else bars
    averages = []
    if interval == "1d":
        for window in AVERAGE_WINDOWS:
            points = _moving_average(bars, window)
            averages.append({"label": f"{window}-day average", "window": window,
                             "points": [point for point in points if point["time"] >= start.isoformat()]})
        bars = [bar for bar in bars if bar["time"] >= start.isoformat()]
        benchmark = [bar for bar in benchmark if bar["time"] >= start.isoformat()]

    freeze_time = None
    if not intraday and bars:
        before = [bar for bar in bars if bar["time"] <= freeze.isoformat()]
        # A freeze before the first bar shown, or long before the bar found, is out of range.
        if before and (freeze - date.fromisoformat(before[-1]["time"])).days <= (ENTRY_TOLERANCE_DAYS if interval == "1d" else 7):
            freeze_time = before[-1]["time"]
    rebase_time = freeze_time or (bars[0]["time"] if bars else None)
    line = _rebased(bars, benchmark, rebase_time)
    error = None
    if not bars:
        error = f"Yahoo Finance returned no {CHART_RANGES[key][2].lower()} bars for {row['ticker']}; try another range or refresh."
    elif not benchmark:
        error = f"Yahoo Finance returned no bars for the benchmark {row['benchmark']}, so it is not drawn."
    return {
        "run_id": cohort["run_id"],
        "ticker": row["ticker"],
        "company_name": row.get("company_name"),
        "sector": row.get("sector"),
        "exchange": row.get("exchange"),
        "tradingview": row.get("tradingview"),
        # Pages to open in the browser by choice; the dashboard page itself names no web address.
        "links": {
            "tradingview": f"https://www.tradingview.com/chart/?symbol={quote(row.get('tradingview') or row['ticker'], safe='')}",
            "yahoo": f"https://finance.yahoo.com/quote/{quote(row['ticker'], safe='')}",
        },
        "benchmark": row["benchmark"],
        "benchmark_label": BENCHMARK_LABELS.get(row["benchmark"], row["benchmark"]),
        "group": {key_: group[key_] for key_ in ("key", "label", "model_version", "as_of", "results_due", "next_result", "trading_days")},
        "row": {key_: value for key_, value in row.items() if key_ != "path"},
        "list": [
            {
                "key": item["key"],
                "label": item["label"],
                "names": [
                    {field: name.get(field) for field in ("ticker", "company_name", "position", "state", "status", "return_percent", "excess_percent")}
                    for name in item["rows"]
                ],
            }
            for item in view["groups"]
        ],
        "prices_fetched_at": view["fetched_at"],
        "prices_refresh_due": view["refresh_due"],
        "range": key,
        "ranges": [{"key": name, "label": label} for name, (_, _, label) in CHART_RANGES.items()],
        "interval": interval,
        "intraday": intraday,
        "bars": bars,
        "benchmark_line": line,
        "rebase": {"time": rebase_time, "basis": "freeze" if freeze_time else "range_start"},
        "averages": averages,
        "freeze_time": freeze_time,
        "fetched_at": now.isoformat(),
        "cache_minutes": CHART_CACHE_MINUTES["intraday" if intraday else "daily"],
        "error": error,
    }


def yahoo_bars(ticker: str, start: date, interval: str) -> list[Bar]:
    """Adjusted bars from Yahoo for one ticker; an empty list when it fails.

    Daily and weekly bars are keyed by date. Intraday bars are keyed by the
    exchange's local wall-clock time written as if it were UTC, which is how
    the chart library shows local market hours without a time-zone setting.
    """
    import calendar
    import yfinance as yf

    try:
        frame = yf.Ticker(ticker).history(start=start.isoformat(), interval=interval, auto_adjust=True)
    except Exception:  # noqa: BLE001 - the provider raises many kinds; the view reports an empty chart
        return []
    if frame is None or frame.empty:
        return []
    bars = []
    intraday = interval in INTRADAY_INTERVALS
    for index, values in frame.iterrows():
        moment = index.to_pydatetime()
        stamp = calendar.timegm(moment.replace(tzinfo=None).timetuple()) if intraday else moment.date().isoformat()
        bars.append({
            "time": stamp,
            "open": values.get("Open"), "high": values.get("High"), "low": values.get("Low"),
            "close": values.get("Close"), "volume": values.get("Volume"),
        })
    return bars


def _clean_bars(bars) -> list[Bar]:
    """Bars with positive prices, one per time, in time order."""
    cleaned = {}
    for bar in bars or []:
        try:
            values = {field: float(bar[field]) for field in ("open", "high", "low", "close")}
        except (TypeError, ValueError, KeyError):
            continue
        if not all(value > 0 and value == value for value in values.values()):
            continue
        time = bar.get("time")
        if isinstance(time, str):
            try:
                date.fromisoformat(time[:10])
            except ValueError:
                continue
            time = time[:10]
        elif not isinstance(time, int):
            continue
        try:
            volume = float(bar.get("volume") or 0)
        except (TypeError, ValueError):
            volume = 0.0
        values = {field: round(value, 6) for field, value in values.items()}
        values["high"] = max(values.values())
        values["low"] = min(values["open"], values["close"], values["low"])
        cleaned[time] = {"time": time, **values, "volume": volume if volume == volume and volume > 0 else 0.0}
    return [cleaned[time] for time in sorted(cleaned)]


def _moving_average(bars: list[Bar], window: int) -> list[dict]:
    points, total = [], 0.0
    for index, bar in enumerate(bars):
        total += bar["close"]
        if index >= window:
            total -= bars[index - window]["close"]
        if index >= window - 1:
            points.append({"time": bar["time"], "value": round(total / window, 6)})
    return points


def _rebased(bars: list[Bar], benchmark: list[Bar], rebase_time) -> list[dict]:
    """The benchmark scaled to start at the name's close at ``rebase_time``."""
    if not bars or not benchmark or rebase_time is None:
        return []
    times = [bar["time"] for bar in benchmark]

    def close_at(time):
        index = bisect_right(times, time) - 1
        return benchmark[index]["close"] if index >= 0 else None

    own = next((bar["close"] for bar in bars if bar["time"] == rebase_time), None)
    base = close_at(rebase_time)
    if own is None or base is None:
        return []
    line = []
    for bar in bars:
        value = close_at(bar["time"])
        if value is not None:
            line.append({"time": bar["time"], "value": round(own * value / base, 6)})
    return line


# ---------------------------------------------------------------- export

def tradingview_symbol(ticker: str, exchange: str | None = None) -> str:
    """A Yahoo ticker as a TradingView symbol, prefixed with its exchange when known."""
    base, prefix = ticker.upper(), TRADINGVIEW_EXCHANGES.get(str(exchange or "").upper())
    for suffix, venue in TRADINGVIEW_SUFFIXES.items():
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            prefix = venue
            break
    base = base.replace("-", ".")
    return f"{prefix}:{base}" if prefix else base


def tradingview_watchlist(groups: list[dict]) -> str:
    """A TradingView watchlist import file: sections of comma-separated symbols.

    The screen group is split into sections by AI verdict, in screen order
    within each; the benchmarks close the list.
    """
    parts: list[str] = []

    def section(title: str, rows: list[dict]) -> None:
        symbols = list(dict.fromkeys(row["tradingview"] for row in rows))
        if symbols:
            parts.append(f"###{title}")
            parts.extend(symbols)

    for group in groups:
        rows = group["rows"]
        title = group["label"].split(" · ")[0]
        if group["verdicts"]:
            for key, label, states in VERDICT_GROUPS:
                section(f"{title} - {label}", [row for row in rows if row["state"] in states])
        else:
            section(title, rows)
    benchmarks = sorted({row["benchmark"] for group in groups for row in group["rows"]} | set(MARKET_TICKERS))
    parts.append("###Benchmarks")
    parts.extend(TRADINGVIEW_BENCHMARKS.get(ticker, ticker) for ticker in benchmarks)
    return ",".join(parts)


# ---------------------------------------------------------------- helpers

def _close_on_or_before(closes: list | None, target: date, tolerance: int = ENTRY_TOLERANCE_DAYS):
    if not closes:
        return None
    index = bisect_right(closes, (target.isoformat(), float("inf"))) - 1
    if index < 0:
        return None
    point = closes[index]
    if (target - date.fromisoformat(point[0])).days > tolerance:
        return None
    return point


def _percent(value: float, base: float) -> float:
    return round((value / base - 1.0) * 100.0, 2)


def _mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 2) if values else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def _utc_date(value: str) -> date:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.date()


def _read_json(path: Path):
    with Path(path).open("r", encoding="utf-8") as file:
        return json.load(file)


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(payload, file, separators=(",", ":"))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
