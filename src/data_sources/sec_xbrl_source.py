"""Compact, cached access to SEC XBRL company facts.

The SEC company-facts API returns every reported fact for a filer, which can
run to several megabytes per company. This source keeps only the concepts
Discovery Engine derives signals from, stores that compact extract on disk
with a freshness window, and paces requests below the SEC's published limit.
Every retained fact keeps its ``filed`` date so downstream code can reason
point-in-time about what was knowable on a given day.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Callable
from urllib.request import Request, urlopen


TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
# Bumped when the extract shape changes (v2: per-row units, IFRS aliases).
# sec-facts-3 added weighted-average basic shares, the only share count many
# multi-class filers report as one total (2026-10-27). sec-facts-4 keeps money
# facts in every reporting currency, not only U.S. and Canadian dollars.
# sec-facts-5 reads debt from every common tag, not two short alias lists,
# after the AI review found debt missing at 14 of 45 names (2026-10-29).
# sec-facts-6 adds facts read from filings company facts skipped (2026-10-29).
# sec-facts-7 reads capital spending as a total and three slices after the AI
# review found free cash flow equal to operating cash flow at 5 of 40 names
# (2026-11-18). sec-facts-8 adds us-gaap ProfitLoss, plain Cash, other loans
# payable and debt-instrument carrying amounts, also from that review.
EXTRACT_VERSION = "sec-facts-8"

# Ordered aliases per concept: the first taxonomy tag with usable data wins
# for each period, but every alias is retained so coverage can be measured.
# Money facts are kept in whatever ISO currency the filer reports; the history
# picks the dominant one and valuation converts it at a known rate or skips.
MONEY_UNITS = "currency"

CONCEPTS: dict[str, dict] = {
    "revenue": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:Revenues",
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
            "us-gaap:SalesRevenueNet",
            "us-gaap:SalesRevenueGoodsNet",
            "ifrs-full:Revenue",
            "ifrs-full:RevenueFromContractsWithCustomers",
        ],
    },
    "gross_profit": {
        "units": MONEY_UNITS, "kind": "duration",
        "tags": ["us-gaap:GrossProfit", "ifrs-full:GrossProfit"],
    },
    "operating_income": {
        "units": MONEY_UNITS, "kind": "duration",
        "tags": ["us-gaap:OperatingIncomeLoss", "ifrs-full:ProfitLossFromOperatingActivities"],
    },
    "net_income": {
        "units": MONEY_UNITS, "kind": "duration",
        # ProfitLoss includes minority interests; it is used only for periods
        # with no NetIncomeLoss (UTMD and JYNT, Nov 2026).
        "tags": ["us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss", "ifrs-full:ProfitLoss"],
    },
    "operating_cash_flow": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            "ifrs-full:CashFlowsFromUsedInOperatingActivities",
        ],
    },
    # Capital spending is reported under tags that cover different slices, so
    # it is kept as several concepts and combined in
    # fundamentals_pit.capital_expenditure_ttm: the filer's own total, or
    # plant and equipment plus resource and software spending.
    # Plant and equipment.
    "capital_expenditure": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
            "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        ],
    },
    # The filer's own total of plant, equipment and intangibles.
    "capex_total": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:PaymentsToAcquireProductiveAssets",
            "ifrs-full:PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets",
        ],
    },
    # Oil, gas and mining properties, which producers report instead of
    # plant and equipment (GTE, Nov 2026).
    "capex_resource": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:PaymentsToAcquireOilAndGasPropertyAndEquipment",
            "us-gaap:PaymentsToAcquireOilAndGasProperty",
            "us-gaap:PaymentsToAcquireMiningAssets",
        ],
    },
    # Capitalised and purchased software.
    "capex_software": {
        "units": MONEY_UNITS,
        "kind": "duration",
        "tags": [
            "us-gaap:PaymentsToDevelopSoftware",
            "us-gaap:PaymentsForSoftware",
        ],
    },
    "cash": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "tags": [
            "us-gaap:CashAndCashEquivalentsAtCarryingValue",
            "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            "ifrs-full:CashAndCashEquivalents",
            # Filers with no cash equivalents report plain cash (CCLD, Nov 2026).
            "us-gaap:Cash",
        ],
    },
    # Debt is reported under many tags that cover different slices, so it is
    # kept as several concepts and combined in fundamentals_pit.total_debt.
    # "combine" says how one concept's tags add up for a balance-sheet date:
    # "alias" (default) keeps the best-priority tag, "sum" adds every tag
    # reported, and "max" keeps the largest.
    # The filer's own total of all debt (and finance leases).
    "debt_total_reported": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "tags": [
            "us-gaap:DebtAndCapitalLeaseObligations",
            "us-gaap:DebtLongtermAndShorttermCombinedAmount",
        ],
    },
    # Broad totals that can still leave out short-term borrowings (US GAAP
    # LongTermDebt) or debt securities (IFRS Borrowings at some filers).
    "debt_broad": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "combine": "max",
        # DebtInstrumentCarryingAmount, reported without dimensions, is the
        # carrying amount of every debt instrument (TRTX, Nov 2026: $4.2B).
        "tags": [
            "us-gaap:LongTermDebt",
            "ifrs-full:Borrowings",
            "us-gaap:DebtInstrumentCarryingAmount",
        ],
    },
    # Noncurrent debt as one figure.
    "long_term_debt": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "tags": [
            "us-gaap:LongTermDebtNoncurrent",
            "us-gaap:LongTermDebtAndCapitalLeaseObligations",
            "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings",
            "ifrs-full:NoncurrentBorrowings",
        ],
    },
    # Current debt as one figure.
    "short_term_debt": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "tags": [
            "us-gaap:DebtCurrent",
            "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
            "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",
            "ifrs-full:CurrentBorrowings",
        ],
    },
    # Noncurrent debt reported instrument by instrument.
    "debt_noncurrent_parts": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "combine": "sum",
        "tags": [
            "us-gaap:LongTermLineOfCredit",
            "us-gaap:ConvertibleDebtNoncurrent",
            "us-gaap:ConvertibleLongTermNotesPayable",
            "us-gaap:LongTermNotesPayable",
            "us-gaap:LongTermLoansPayable",
            "us-gaap:OtherLongTermDebtNoncurrent",
            "us-gaap:SeniorLongTermNotes",
            "us-gaap:SecuredLongTermDebt",
            "us-gaap:UnsecuredLongTermDebt",
            "us-gaap:OtherLoansPayableLongTerm",
            "ifrs-full:LongtermBorrowings",
            "ifrs-full:NoncurrentDebtInstrumentsIssued",
            "ifrs-full:NoncurrentPortionOfNoncurrentNotesAndDebenturesIssued",
        ],
    },
    # Current debt reported instrument by instrument: the current portion of
    # long-term debt and short-term borrowings are separate amounts.
    "debt_current_parts": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "combine": "sum",
        "tags": [
            "us-gaap:LongTermDebtCurrent",
            "us-gaap:ShortTermBorrowings",
            "us-gaap:LinesOfCreditCurrent",
            "us-gaap:ConvertibleDebtCurrent",
            "us-gaap:ConvertibleNotesPayableCurrent",
            "us-gaap:NotesPayableCurrent",
            "us-gaap:LoansPayableCurrent",
            "us-gaap:OtherLongTermDebtCurrent",
            "us-gaap:SecuredDebtCurrent",
            "us-gaap:OtherLoansPayableCurrent",
            "us-gaap:CommercialPaper",
            "ifrs-full:ShorttermBorrowings",
            "ifrs-full:CurrentPortionOfLongtermBorrowings",
            "ifrs-full:CurrentPortionOfNoncurrentNotesAndDebenturesIssued",
        ],
    },
    # Credit-line balances reported without a current or noncurrent split.
    "debt_credit_lines": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "tags": ["us-gaap:LineOfCredit"],
    },
    # Notes and loans reported without a split. These tags overlap (senior
    # notes are notes payable), so the largest is kept, never the sum.
    "debt_notes": {
        "units": MONEY_UNITS,
        "kind": "instant",
        "combine": "max",
        "tags": [
            "us-gaap:NotesPayable",
            "us-gaap:LoansPayable",
            "us-gaap:ConvertibleNotesPayable",
            "us-gaap:ConvertibleDebt",
            "us-gaap:SeniorNotes",
            "us-gaap:SecuredDebt",
            "us-gaap:UnsecuredDebt",
            "us-gaap:OtherLongTermDebt",
            "us-gaap:OtherBorrowings",
            # CCLD, Nov 2026: $37.3M of loans under this tag alone.
            "us-gaap:OtherLoansPayable",
        ],
    },
    "stockholders_equity": {
        "units": MONEY_UNITS, "kind": "instant",
        "tags": ["us-gaap:StockholdersEquity", "ifrs-full:Equity"],
    },
    "shares_outstanding": {
        "units": ["shares"],
        "kind": "instant",
        "tags": [
            "dei:EntityCommonStockSharesOutstanding",
            "us-gaap:CommonStockSharesOutstanding",
            "ifrs-full:NumberOfSharesOutstanding",
        ],
    },
    # Companies with several share classes often report period-end shares
    # per class only, which company facts omit, but report the income
    # statement's weighted-average count as one total every quarter.
    "weighted_average_shares": {
        "units": ["shares"],
        "kind": "duration",
        "tags": [
            "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
            "ifrs-full:WeightedAverageShares",
        ],
    },
}

FACT_FIELDS = ("start", "end", "filed", "form", "fy", "fp", "val")


@dataclass
class SecCacheStats:
    """Track compact-extract cache behavior during one collection."""

    hits: int = 0
    misses: int = 0
    expired: int = 0
    read_errors: int = 0
    requests: int = 0


@dataclass
class SecXbrlSource:
    """Fetch, compact, and cache SEC company facts for U.S. filers."""

    user_agent: str
    cache_directory: Path
    ttl_hours: float = 168.0
    request_interval_seconds: float = 0.11
    concepts: dict = field(default_factory=lambda: CONCEPTS)
    fetcher: Callable[[str, dict[str, str]], bytes] | None = None
    clock: Callable[[], float] = time.time
    # Shared with other SEC sources so their combined rate stays in bounds.
    pacer: object | None = None
    # Reads filings company facts left out (sec_filing_facts); None skips it.
    filing_supplement: object | None = None

    def __post_init__(self) -> None:
        if not self.user_agent or "@" not in self.user_agent:
            raise ValueError(
                "SEC_USER_AGENT must identify an organization and contact email."
            )
        if self.ttl_hours < 0:
            raise ValueError("SEC cache TTL cannot be negative.")
        if self.request_interval_seconds < 0:
            raise ValueError("SEC request interval cannot be negative.")
        self.cache_directory = Path(self.cache_directory)
        # Company facts compress about tenfold; _fetch decompresses.
        self.headers = {"User-Agent": self.user_agent, "Accept-Encoding": "gzip"}
        self.fetcher = self.fetcher or _fetch
        self.stats = SecCacheStats()
        self._pace_lock = threading.Lock()
        self._map_lock = threading.Lock()
        self._last_request = 0.0
        self._ticker_map: dict[str, dict] | None = None

    def cik_for(self, ticker: str) -> str | None:
        """Return the zero-padded CIK for a ticker, or None when unmapped."""
        if self._ticker_map is None:
            with self._map_lock:
                if self._ticker_map is None:
                    self._ticker_map = self._load_ticker_map()
        row = self._ticker_map.get(str(ticker).strip().upper())
        return str(row["cik_str"]).zfill(10) if row else None

    def ticker_map(self) -> dict[str, dict]:
        """Every SEC ticker with its CIK and registrant title."""
        if self._ticker_map is None:
            with self._map_lock:
                if self._ticker_map is None:
                    self._ticker_map = self._load_ticker_map()
        return dict(self._ticker_map)

    def title_for(self, ticker: str) -> str | None:
        """Return the SEC registrant title for a ticker, or None when unmapped."""
        if self._ticker_map is None:
            with self._map_lock:
                if self._ticker_map is None:
                    self._ticker_map = self._load_ticker_map()
        row = self._ticker_map.get(str(ticker).strip().upper())
        return str(row.get("title") or "") or None if row else None

    def get_cached_company_facts(self, ticker: str) -> dict | None:
        """Return a cached compact extract without any network request."""
        return self._read_cached(self._cache_path(str(ticker).strip().upper()))

    def get_company_facts(self, ticker: str) -> dict:
        """Return the compact fact extract for a ticker from cache or the SEC."""
        ticker = str(ticker).strip().upper()
        path = self._cache_path(ticker)
        cached = self._read_cached(path)
        if cached is not None:
            return cached
        cik = self.cik_for(ticker)
        if cik is None:
            raise LookupError(f"No SEC CIK mapping for {ticker}.")
        raw = self._request(COMPANY_FACTS_URL.format(cik=cik))
        payload = json.loads(raw.decode("utf-8"))
        extract = compact_company_facts(payload, ticker, self.concepts)
        if self.filing_supplement is not None:
            extract = self.filing_supplement.supplement(extract, self.concepts)
        extract["_retrieved_at"] = self.clock()
        _atomic_json(path, extract)
        return extract

    def prefetch(self, tickers: list[str], workers: int = 4, progress=None) -> dict[str, int]:
        """Fetch extracts for many tickers at once, sharing the SEC pacer.

        Names already cached are skipped without a request. Failures are
        counted, not raised: the caller's own lookup reports them per name.
        """
        from concurrent.futures import ThreadPoolExecutor

        wanted = sorted({str(ticker).strip().upper() for ticker in tickers if ticker})
        counts = {"requested": len(wanted), "cached": 0, "fetched": 0, "failed": 0}
        lock = threading.Lock()

        def warm(ticker: str) -> str:
            if self.get_cached_company_facts(ticker) is not None:
                outcome = "cached"
            else:
                try:
                    self.get_company_facts(ticker)
                    outcome = "fetched"
                except Exception:  # noqa: BLE001 - reported per name later
                    outcome = "failed"
            with lock:
                counts[outcome] += 1
            return ticker

        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            for index, ticker in enumerate(pool.map(warm, wanted), start=1):
                if progress is not None:
                    progress("sec-facts-prefetch", index, len(wanted), ticker)
        return counts

    def _load_ticker_map(self) -> dict[str, dict]:
        path = self.cache_directory / "company_tickers.json"
        cached = self._read_cached(path)
        if cached is None:
            raw = self._request(TICKER_MAP_URL)
            rows = json.loads(raw.decode("utf-8"))
            cached = {
                str(row.get("ticker", "")).upper(): {
                    "cik_str": row.get("cik_str"),
                    "title": row.get("title"),
                }
                for row in (rows.values() if isinstance(rows, dict) else rows)
                if row.get("ticker")
            }
            cached["_extract_version"] = EXTRACT_VERSION
            cached["_retrieved_at"] = self.clock()
            _atomic_json(path, cached)
        return {key: value for key, value in cached.items() if not key.startswith("_")}

    def _request(self, url: str) -> bytes:
        if self.pacer is not None:
            self.pacer.wait()
            with self._pace_lock:
                self.stats.requests += 1
            return self.fetcher(url, self.headers)
        with self._pace_lock:
            wait = self.request_interval_seconds - (self.clock() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = self.clock()
            self.stats.requests += 1
        return self.fetcher(url, self.headers)

    def _cache_path(self, ticker: str) -> Path:
        digest = hashlib.sha256(f"{EXTRACT_VERSION}|{ticker}".encode("utf-8")).hexdigest()
        return self.cache_directory / f"{digest}.json"

    def _read_cached(self, path: Path) -> dict | None:
        if not path.is_file():
            self.stats.misses += 1
            return None
        try:
            with path.open("r", encoding="utf-8") as file:
                value = json.load(file)
        except (OSError, json.JSONDecodeError, TypeError):
            self.stats.read_errors += 1
            return None
        if not isinstance(value, dict) or value.get("_extract_version") != EXTRACT_VERSION:
            self.stats.read_errors += 1
            return None
        retrieved = value.get("_retrieved_at")
        if not isinstance(retrieved, (int, float)) or (
            self.clock() - float(retrieved) > self.ttl_hours * 3600
        ):
            self.stats.expired += 1
            return None
        self.stats.hits += 1
        return value


def compact_company_facts(
    payload: dict,
    ticker: str,
    concepts: dict | None = None,
) -> dict:
    """Reduce a company-facts response to the configured concepts.

    The result maps each concept to a list of fact dictionaries with
    ``start`` (duration facts only), ``end``, ``filed``, ``form``, ``fy``,
    ``fp``, ``val``, and the ``tag`` they came from. Facts are sorted by
    ``end`` then ``filed`` so downstream lookups are deterministic.
    """
    concepts = concepts or CONCEPTS
    facts_by_taxonomy = payload.get("facts", {}) if isinstance(payload, dict) else {}
    extract: dict[str, list[dict]] = {}
    tags_found: dict[str, list[str]] = {}
    for concept, spec in concepts.items():
        rows: list[dict] = []
        seen: set[tuple] = set()
        found = []
        for tag in spec["tags"]:
            taxonomy, _, name = tag.partition(":")
            units = (
                facts_by_taxonomy.get(taxonomy, {}).get(name, {}).get("units", {})
            )
            wanted = spec.get("units", [spec.get("unit")])
            if wanted == MONEY_UNITS:
                wanted = sorted(unit for unit in units if _is_currency(unit))
            unit_entries = [(unit, units.get(unit, [])) for unit in wanted]
            if any(entries for _, entries in unit_entries):
                found.append(tag)
            for unit, entries in unit_entries:
              for entry in entries:
                row = _fact_row(entry, spec["kind"], tag)
                if row is None:
                    continue
                row["unit"] = unit
                key = (row.get("start"), row["end"], row["filed"], row["val"], unit)
                if key in seen:
                    continue
                seen.add(key)
                rows.append(row)
        rows.sort(key=lambda row: (row["end"], row["filed"], row.get("start") or ""))
        extract[concept] = rows
        tags_found[concept] = found
    return {
        "_extract_version": EXTRACT_VERSION,
        "ticker": str(ticker).upper(),
        "cik": str(payload.get("cik", "")) if isinstance(payload, dict) else "",
        "entity_name": payload.get("entityName") if isinstance(payload, dict) else None,
        "tags_found": tags_found,
        "facts": extract,
    }


def _is_currency(unit: object) -> bool:
    """An ISO 4217 code as company facts writes it: three capital letters."""
    return isinstance(unit, str) and len(unit) == 3 and unit.isalpha() and unit.isupper()


def _fact_row(entry: dict, kind: str, tag: str) -> dict | None:
    if not isinstance(entry, dict):
        return None
    end = entry.get("end")
    filed = entry.get("filed")
    value = entry.get("val")
    if not end or not filed or value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    start = entry.get("start")
    if kind == "duration" and not start:
        return None
    if kind == "instant" and start:
        return None
    return {
        "start": start if kind == "duration" else None,
        "end": str(end),
        "filed": str(filed),
        "form": str(entry.get("form") or ""),
        "fy": entry.get("fy"),
        "fp": entry.get("fp"),
        "val": value,
        "tag": tag,
    }


def _fetch(url: str, headers: dict[str, str]) -> bytes:
    request = Request(url, headers=headers)
    with urlopen(request, timeout=60) as response:
        body = response.read()
        if str(response.headers.get("Content-Encoding", "")).lower() == "gzip":
            body = gzip.decompress(body)
        return body


def _atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.stem}-", suffix=".json", dir=path.parent,
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(data, file, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
