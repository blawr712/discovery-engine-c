"""Market conditions on a date, recorded so results can be read against them.

This module only describes the market. It never times entries, scales
exposure, or changes a score, rank or screen status. A snapshot is taken as
of a run's anchor date and frozen with that run's cohort, so every forward
result is reported next to the conditions it was earned in. Its regime labels
are fixed rules, versioned like a model, so they cannot be redrawn after the
outcomes are known.

Everything comes from daily closes the existing price source already serves:
index ETFs, the VIX, Treasury yields, a credit proxy (high-yield bonds against
Treasuries), sector ETFs, and breadth measured on the run's own names.
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timezone
from statistics import median

import numpy as np
import pandas as pd

from src.liquidity import liquidity_eligible

MARKET_CONTEXT_VERSION = "market-context-v1"
REGIME_VERSION = "market-regime-v1"

# Series used, by role. The two market indexes are the cohorts' benchmarks.
MARKETS = {
    "us": ("SPY", "S&P 500 (SPY)"),
    "us_small": ("IWM", "Russell 2000 (IWM)"),
    "canada": ("XIU.TO", "S&P/TSX 60 (XIU)"),
}
VOLATILITY_SYMBOL = "^VIX"
YIELD_SYMBOLS = {"ten_year": "^TNX", "three_month": "^IRX"}
CREDIT_SYMBOLS = {"high_yield": "HYG", "treasuries": "IEF"}
SECTORS = {
    "XLB": "Materials", "XLC": "Communication Services", "XLE": "Energy",
    "XLF": "Financials", "XLI": "Industrials", "XLK": "Technology",
    "XLP": "Consumer Staples", "XLRE": "Real Estate", "XLU": "Utilities",
    "XLV": "Health Care", "XLY": "Consumer Discretionary",
}

TRADING_DAYS = {"1M": 21, "3M": 63, "6M": 126, "12M": 252}
SMA_WINDOW = 200
HIGH_WINDOW = 252
VOLATILITY_WINDOW = 63
# A U.S. session has closed by 21:00 UTC in both standard and daylight time,
# so an anchor before then uses the previous session's close. This keeps a
# snapshot the same whenever it is rebuilt.
SESSION_CLOSE_UTC = time(21, 0)

# market-regime-v1. Fixed on 2026-11-03 before any cohort was read against
# it (DECISIONS.md). Drawdown is from the trailing 252-session closing high.
BEAR_DRAWDOWN = 20.0
CORRECTION_DRAWDOWN = 10.0
VIX_HIGH = 25.0
VIX_LOW = 15.0
BREADTH_NEAR_HIGH = 0.9   # within 10% of the 240-session high


def symbols() -> list[str]:
    """Every series a snapshot reads."""
    return sorted(
        {symbol for symbol, _ in MARKETS.values()}
        | {VOLATILITY_SYMBOL}
        | set(YIELD_SYMBOLS.values())
        | set(CREDIT_SYMBOLS.values())
        | set(SECTORS)
    )


def last_session(anchor: datetime) -> date:
    """The last session whose close was known at ``anchor``."""
    moment = anchor if anchor.tzinfo else anchor.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    if moment.time() >= SESSION_CLOSE_UTC:
        return moment.date()
    return (pd.Timestamp(moment.date()) - pd.Timedelta(days=1)).date()


def closes_through(history: pd.DataFrame | None, through: date) -> pd.Series:
    """Positive closes dated on or before ``through``, oldest first."""
    if history is None or history.empty or "Close" not in history:
        return pd.Series(dtype=float)
    dates = pd.to_datetime(history["Date"] if "Date" in history else history.index)
    dates = pd.DatetimeIndex(dates).tz_localize(None) if getattr(dates, "tz", None) else pd.DatetimeIndex(dates)
    series = pd.Series(
        pd.to_numeric(history["Close"], errors="coerce").to_numpy(dtype=float),
        index=dates.normalize(),
    )
    series = series[(series.index <= pd.Timestamp(through)) & np.isfinite(series) & (series > 0)]
    return series[~series.index.duplicated(keep="last")].sort_index()


def trend(closes: pd.Series) -> dict:
    """Level, trend, drawdown, returns and volatility of one price series."""
    values = closes.to_numpy(dtype=float)
    if len(values) == 0:
        return {"available": False}
    last = float(values[-1])
    result: dict = {
        "available": True,
        "as_of": _as_of(closes),
        "close": round(last, 4),
        "sessions": int(len(values)),
    }
    if len(values) >= SMA_WINDOW:
        sma = float(values[-SMA_WINDOW:].mean())
        result["sma_200"] = round(sma, 4)
        result["percent_vs_sma_200"] = _pct(last / sma - 1)
        result["above_sma_200"] = bool(last > sma)
    window = values[-HIGH_WINDOW:]
    result["drawdown_from_high_percent"] = _pct(1 - last / float(window.max()))
    for label, days in TRADING_DAYS.items():
        if len(values) > days:
            result[f"return_{label}_percent"] = _pct(last / float(values[-1 - days]) - 1)
    if len(values) > VOLATILITY_WINDOW:
        returns = np.diff(np.log(values[-VOLATILITY_WINDOW - 1:]))
        result["volatility_3m_percent"] = _pct(float(returns.std(ddof=1)) * math.sqrt(252))
    return result


def level(closes: pd.Series) -> dict:
    """Latest value of a quoted level (a yield or the VIX) with its context."""
    values = closes.to_numpy(dtype=float)
    if len(values) == 0:
        return {"available": False}
    last = float(values[-1])
    year = values[-HIGH_WINDOW:]
    result = {
        "available": True,
        "as_of": _as_of(closes),
        "value": round(last, 3),
        "one_year_percentile": round(float((year <= last).mean()) * 100, 1),
    }
    for label, days in (("1M", 21), ("3M", 63), ("12M", 252)):
        if len(values) > days:
            result[f"change_{label}"] = round(last - float(values[-1 - days]), 3)
    return result


def breadth(rows: list[dict], statuses: dict[str, str] | None = None) -> dict:
    """How many of the run's tradeable names are rising and near their highs.

    Read from the price signals each row already carries, so breadth costs no
    extra provider calls: the six-month return skipping the latest month
    (``v2_momentum_medium``) and the close against the 240-session high
    (``v2_high_proximity``).
    """
    statuses = statuses or {}
    groups: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("status") != "OK" or not liquidity_eligible(row):
            continue
        country = str(row.get("country") or "").upper() or "other"
        groups.setdefault(country, []).append(row)
        groups.setdefault("all", []).append(row)
        if statuses.get(str(row.get("ticker"))) in ("passes", "passes_bank_lane"):
            groups.setdefault("screen", []).append(row)
    return {name: _breadth_stats(members) for name, members in sorted(groups.items())}


def _breadth_stats(rows: list[dict]) -> dict:
    momentum = [v for v in (_number(r.get("v2_momentum_medium")) for r in rows) if v is not None]
    proximity = [v for v in (_number(r.get("v2_high_proximity")) for r in rows) if v is not None]
    return {
        "names": len(rows),
        "rising_6m_percent": _share(sum(v > 0 for v in momentum), len(momentum)),
        "near_high_percent": _share(sum(v >= BREADTH_NEAR_HIGH for v in proximity), len(proximity)),
        "median_drawdown_from_high_percent": (
            _pct(1 - median(proximity)) if proximity else None
        ),
    }


def market_regime(index: dict) -> str | None:
    """market-regime-v1 trend label for one market index's ``trend`` stats."""
    # A label needs a full moving-average window; a short history has no
    # meaningful high to measure a drawdown from either.
    if not index.get("available") or index.get("above_sma_200") is None:
        return None
    drawdown = index["drawdown_from_high_percent"]
    if drawdown >= BEAR_DRAWDOWN:
        return "bear"
    if drawdown >= CORRECTION_DRAWDOWN:
        return "correction"
    return "uptrend" if index["above_sma_200"] else "downtrend"


def volatility_regime(vix: dict) -> str | None:
    if not vix.get("available"):
        return None
    value = vix["value"]
    return "high" if value >= VIX_HIGH else "low" if value < VIX_LOW else "normal"


def size_leadership(us: dict, small: dict) -> str | None:
    key = "return_6M_percent"
    if key not in us or key not in small:
        return None
    return "small_caps_leading" if small[key] > us[key] else "large_caps_leading"


def regimes(snapshot: dict) -> dict:
    """The fixed labels for a snapshot, kept separate from the raw figures."""
    markets = snapshot["markets"]
    return {
        "version": REGIME_VERSION,
        "us": market_regime(markets["us"]),
        # Most of the universe is small caps, which can be in a correction
        # while the S&P 500 sits at a high.
        "us_small": market_regime(markets["us_small"]),
        "canada": market_regime(markets["canada"]),
        "volatility": volatility_regime(snapshot["volatility"]),
        "size_leadership": size_leadership(markets["us"], markets["us_small"]),
    }


def build_snapshot(
    histories: dict[str, pd.DataFrame | None],
    anchor: datetime,
    rows: list[dict] | None = None,
    statuses: dict[str, str] | None = None,
) -> dict:
    """Describe the market at ``anchor`` from price histories keyed by symbol."""
    through = last_session(anchor)
    series = {symbol: closes_through(histories.get(symbol), through) for symbol in symbols()}
    markets = {
        role: {"symbol": symbol, "name": name, **trend(series[symbol])}
        for role, (symbol, name) in MARKETS.items()
    }
    vix = {"symbol": VOLATILITY_SYMBOL, **level(series[VOLATILITY_SYMBOL])}
    yields = {
        name: {"symbol": symbol, **level(series[symbol])}
        for name, symbol in YIELD_SYMBOLS.items()
    }
    curve = None
    if yields["ten_year"].get("available") and yields["three_month"].get("available"):
        curve = round(yields["ten_year"]["value"] - yields["three_month"]["value"], 3)
    credit = _credit(series)
    sectors = []
    for symbol, name in SECTORS.items():
        stats = trend(series[symbol])
        if stats.get("available"):
            sectors.append({
                "symbol": symbol, "name": name,
                "return_3M_percent": stats.get("return_3M_percent"),
                "return_12M_percent": stats.get("return_12M_percent"),
                "above_sma_200": stats.get("above_sma_200"),
            })
    sectors.sort(key=lambda row: (row["return_3M_percent"] is None, -(row["return_3M_percent"] or 0)))
    us, small = markets["us"], markets["us_small"]
    snapshot = {
        "version": MARKET_CONTEXT_VERSION,
        "anchor": anchor.isoformat(),
        "through_session": through.isoformat(),
        "markets": markets,
        "small_minus_large": {
            label: _difference(small.get(f"return_{label}_percent"), us.get(f"return_{label}_percent"))
            for label in ("3M", "6M", "12M")
        },
        "volatility": vix,
        "yields": {**yields, "curve_10y_minus_3m": curve},
        "credit": credit,
        "sectors": sectors,
        "breadth": breadth(rows or [], statuses) if rows is not None else None,
        "missing_series": sorted(symbol for symbol, values in series.items() if values.empty),
        "note": (
            "Describes market conditions only. It never changes a score, rank "
            "or screen status, and it is not a timing signal."
        ),
    }
    snapshot["regime"] = regimes(snapshot)
    return snapshot


def summary(snapshot: dict) -> dict:
    """The compact form frozen into a research cohort."""
    markets = snapshot["markets"]
    breadth_all = (snapshot.get("breadth") or {}).get("all") or {}
    return {
        "version": snapshot["version"],
        "through_session": snapshot["through_session"],
        "regime": snapshot["regime"],
        "us_drawdown_percent": markets["us"].get("drawdown_from_high_percent"),
        "us_percent_vs_sma_200": markets["us"].get("percent_vs_sma_200"),
        "us_small_drawdown_percent": markets["us_small"].get("drawdown_from_high_percent"),
        "canada_drawdown_percent": markets["canada"].get("drawdown_from_high_percent"),
        "vix": snapshot["volatility"].get("value"),
        "curve_10y_minus_3m": snapshot["yields"]["curve_10y_minus_3m"],
        "high_yield_minus_treasuries_3m_percent": snapshot["credit"].get("relative_3M_percent"),
        "small_minus_large_6m_percent": snapshot["small_minus_large"]["6M"],
        "breadth_rising_6m_percent": breadth_all.get("rising_6m_percent"),
        "breadth_near_high_percent": breadth_all.get("near_high_percent"),
        "missing_series": snapshot["missing_series"],
    }


def describe(summary_or_snapshot: dict | None) -> str:
    """One plain line for reports, from a summary or a full snapshot."""
    if not summary_or_snapshot:
        return "not recorded"
    regime = summary_or_snapshot.get("regime") or {}
    if "markets" in summary_or_snapshot:
        summary_or_snapshot = summary(summary_or_snapshot)
    parts = [f"U.S. {regime.get('us') or 'unknown'}"]
    if summary_or_snapshot.get("us_drawdown_percent") is not None:
        parts[-1] += f" ({summary_or_snapshot['us_drawdown_percent']:.1f}% below its high)"
    small = f"U.S. small caps {regime.get('us_small') or 'unknown'}"
    if summary_or_snapshot.get("us_small_drawdown_percent") is not None:
        small += f" ({summary_or_snapshot['us_small_drawdown_percent']:.1f}% below)"
    parts.append(small)
    parts.append(f"Canada {regime.get('canada') or 'unknown'}")
    if summary_or_snapshot.get("vix") is not None:
        parts.append(f"VIX {summary_or_snapshot['vix']:.1f} ({regime.get('volatility')})")
    if regime.get("size_leadership"):
        parts.append(regime["size_leadership"].replace("_", " "))
    return "; ".join(parts) + f", as of {summary_or_snapshot.get('through_session')}"


def _credit(series: dict[str, pd.Series]) -> dict:
    high = trend(series[CREDIT_SYMBOLS["high_yield"]])
    safe = trend(series[CREDIT_SYMBOLS["treasuries"]])
    result = {
        "high_yield_symbol": CREDIT_SYMBOLS["high_yield"],
        "treasuries_symbol": CREDIT_SYMBOLS["treasuries"],
        "available": bool(high.get("available") and safe.get("available")),
    }
    for label in ("1M", "3M", "12M"):
        result[f"relative_{label}_percent"] = _difference(
            high.get(f"return_{label}_percent"), safe.get(f"return_{label}_percent"),
        )
    return result


def _as_of(closes: pd.Series) -> str | None:
    last = closes.index[-1]
    return last.date().isoformat() if hasattr(last, "date") else None


def _difference(left, right):
    if left is None or right is None:
        return None
    return round(left - right, 2)


def _share(count: int, total: int):
    return round(100.0 * count / total, 1) if total else None


def _pct(value: float) -> float:
    return round(float(value) * 100, 2)


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def render_markdown(snapshot: dict, run_id: str | None = None) -> str:
    """A readable page for one snapshot."""
    def fmt(value, suffix="%"):
        return "-" if value is None else f"{value:.2f}{suffix}" if isinstance(value, float) else f"{value}{suffix}"

    regime = snapshot["regime"]
    lines = [
        f"# Market context{f' — {run_id}' if run_id else ''}",
        "",
        f"Through the session of {snapshot['through_session']} "
        f"(anchor {snapshot['anchor']}). Labels: {regime['version']}.",
        "",
        f"**{describe(snapshot)}**",
        "",
        "| Market | Close | vs 200-day | Below high | 1M | 3M | 6M | 12M | Volatility (3M) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for role in ("us", "us_small", "canada"):
        m = snapshot["markets"][role]
        lines.append(
            f"| {m['name']} | {m.get('close', '-')} | {fmt(m.get('percent_vs_sma_200'))} | "
            f"{fmt(m.get('drawdown_from_high_percent'))} | {fmt(m.get('return_1M_percent'))} | "
            f"{fmt(m.get('return_3M_percent'))} | {fmt(m.get('return_6M_percent'))} | "
            f"{fmt(m.get('return_12M_percent'))} | {fmt(m.get('volatility_3m_percent'))} |"
        )
    vix, yields, credit = snapshot["volatility"], snapshot["yields"], snapshot["credit"]
    lines += [
        "",
        f"- VIX: {vix.get('value', '-')} ({regime['volatility']}; "
        f"{vix.get('one_year_percentile', '-')} percentile of the past year)",
        f"- 10-year yield {yields['ten_year'].get('value', '-')}%, 3-month "
        f"{yields['three_month'].get('value', '-')}%, curve {fmt(yields['curve_10y_minus_3m'], ' pts')}",
        f"- High-yield bonds minus Treasuries: 1M {fmt(credit.get('relative_1M_percent'))}, "
        f"3M {fmt(credit.get('relative_3M_percent'))}, 12M {fmt(credit.get('relative_12M_percent'))}",
        f"- Small minus large caps: 3M {fmt(snapshot['small_minus_large']['3M'])}, "
        f"6M {fmt(snapshot['small_minus_large']['6M'])}, 12M {fmt(snapshot['small_minus_large']['12M'])}",
    ]
    if snapshot.get("breadth"):
        lines += [
            "",
            "## Breadth in the run's tradeable names",
            "",
            "| Group | Names | Rising over 6M | Within 10% of high | Median below high |",
            "|---|---|---|---|---|",
        ]
        for name, stats in snapshot["breadth"].items():
            lines.append(
                f"| {name} | {stats['names']} | {fmt(stats['rising_6m_percent'])} | "
                f"{fmt(stats['near_high_percent'])} | {fmt(stats['median_drawdown_from_high_percent'])} |"
            )
    if snapshot["sectors"]:
        lines += ["", "## U.S. sectors, by 3-month return", "", "| Sector | 3M | 12M | Above 200-day |", "|---|---|---|---|"]
        for row in snapshot["sectors"]:
            above = {True: "yes", False: "no"}.get(row["above_sma_200"], "-")
            lines.append(f"| {row['name']} ({row['symbol']}) | {fmt(row['return_3M_percent'])} | "
                         f"{fmt(row['return_12M_percent'])} | {above} |")
    if snapshot["missing_series"]:
        lines += ["", f"Missing series: {', '.join(snapshot['missing_series'])}."]
    lines += ["", snapshot["note"], ""]
    return "\n".join(lines)
