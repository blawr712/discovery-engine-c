"""The dashboard's view of a run's AI reviews, frozen or not yet frozen.

A frozen run is read from its artifact (``ai_reviews_RUN_ID.json``, else the
dry-run one). A run whose reviews are still in ``data/ai_review/RUN_ID`` is
read through the same validation ``--ai-review-check`` uses, and is labelled
as not frozen: nothing here writes, freezes or re-runs a review. Names keep
the screen's order, never sorted by verdict, so the view cannot read as a
ranking. Peer tables and packets are used only when their hash matches the
one recorded for the review.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from src.ai_review_freeze import check_reviews
from src.ai_review_report import DISCOUNT_LABELS, METRIC_LABELS, SEVERITY_ORDER, report_names
from src.ai_review_resolution import load_ai_reviews

SEVERITIES = ("serious", "concern", "info")
VERDICTS = ("clear", "caution", "avoid", "not_reviewed")
FIELD_LABELS = {
    **METRIC_LABELS,
    "currency": "Currency",
    "latest_close": "Share price",
    "market_cap": "Market cap (quote)",
    "pit_market_cap": "Market cap",
    "pit_revenue_ttm": "Revenue, TTM",
    "pit_shares_outstanding": "Shares outstanding",
    "pit_net_income_ttm": "Net income, TTM",
    "pit_cash": "Cash",
    "pit_total_debt": "Total debt",
    "pit_net_cash": "Net cash",
    "pit_fcf_margin_ttm": "Free cash flow margin",
    "pit_fcf_yield": "Free cash flow yield",
    "pit_debt_coverage": "Debt coverage",
    "pit_split_factor": "Split factor",
    "pit_report_age_days": "Report age (days)",
}
AREA_LABELS = {
    "earnings_quality": "Earnings quality",
    "balance_sheet": "Balance sheet",
    "dilution": "Dilution",
    "going_concern": "Going concern",
    "pending_event": "Pending event",
    "business": "Business",
    "governance": "Governance",
}
DEAL_LABELS = {
    "possible_agreed_deal": "Possible agreed deal",
    "issuer_tender_offer": "Issuer tender offer",
    "merger_registration_only": "Merger registration only",
}
MONEY_FIELDS = {
    "market_cap", "pit_market_cap", "pit_revenue_ttm", "pit_net_income_ttm", "pit_cash",
    "pit_total_debt", "pit_net_cash", "market_cap_usd", "revenue_ttm_usd",
}
COUNT_FIELDS = {"pit_shares_outstanding", "pit_report_age_days"}
PRICE_FIELDS = {"latest_close"}
# What the company page shows from the packet: the figures the reviewer was given.
SCREEN_FIELDS = (
    "pit_sales_yield", "pit_earnings_yield", "pit_fcf_yield", "pit_operating_margin_ttm",
    "pit_fcf_margin_ttm", "pit_net_cash_to_market_cap", "pit_share_change_1y",
    "pit_revenue_growth_ttm",
)


def field_kind(field: str) -> str:
    if field in MONEY_FIELDS:
        return "money"
    if field in COUNT_FIELDS:
        return "count"
    if field in PRICE_FIELDS:
        return "price"
    if field in ("pit_sales_yield", "pit_debt_coverage"):
        return "multiple"
    if field in ("currency", "pit_split_factor"):
        return "number"
    return "ratio"


FIELD_NAME = re.compile(r"\b(?:pit_[a-z0-9_]+|net_margin_ttm|market_cap_usd|revenue_ttm_usd)\b")


def readable(value: object) -> object:
    """Reviewer prose with field names written as words; quotes are never passed here."""
    if not isinstance(value, str):
        return value

    def word(match: re.Match) -> str:
        label = FIELD_LABELS.get(match.group(0))
        return label[0].lower() + label[1:] if label else match.group(0)

    return FIELD_NAME.sub(word, value)


def field_label(field: object) -> str:
    name = str(field)
    return FIELD_LABELS.get(name, name.removeprefix("pit_").replace("_", " ").capitalize())


def review_runs(output_directory: Path, review_directory: Path) -> list[str]:
    """Runs with frozen reviews or a prepared review folder, oldest first."""
    found = set()
    for pattern, prefix in (("ai_reviews_*.json", "ai_reviews_"), ("ai_review_dry_run_*.json", "ai_review_dry_run_")):
        for path in Path(output_directory).glob(pattern):
            if path.name.startswith("ai_review_dry_run_report_"):
                continue
            found.add(path.stem.removeprefix(prefix))
    if Path(review_directory).is_dir():
        for path in Path(review_directory).glob("*/selection.json"):
            found.add(path.parent.name)
    return sorted(found)


def signature(output_directory: Path, review_directory: Path, run_id: str) -> tuple:
    """Changes whenever the files a review set is built from change."""
    parts = []
    reports = tuple(report_names(run_id, dry_run)[0] for dry_run in (False, True))
    for name in (f"ai_reviews_{run_id}.json", f"ai_review_dry_run_{run_id}.json", *reports):
        path = Path(output_directory) / name
        if path.is_file():
            parts.append((name, path.stat().st_mtime_ns))
    folder = Path(review_directory) / run_id
    if not parts and (folder / "selection.json").is_file():
        parts.append(("selection.json", (folder / "selection.json").stat().st_mtime_ns))
        for path in sorted(folder.glob("*/review.json")):
            parts.append((path.parent.name, path.stat().st_mtime_ns))
    resolution = Path(output_directory) / f"baseline_resolution_research_{run_id}.json"
    if resolution.is_file():
        parts.append((resolution.name, resolution.stat().st_mtime_ns))
    return tuple(parts)


def load_review_set(output_directory: Path, review_directory: Path, run_id: str) -> dict | None:
    """A run's reviews, frozen if a frozen artifact exists, else as checked now."""
    output_directory, review_directory = Path(output_directory), Path(review_directory)
    folder = review_directory / run_id
    artifact = load_ai_reviews(output_directory, run_id)
    frozen = artifact is not None
    if artifact is None:
        if not (folder / "selection.json").is_file():
            return None
        artifact = check_reviews(folder)
        for entry in artifact["names"]:
            entry["verdict"] = (entry.get("review") or {}).get("verdict") if entry["status"] in (
                "valid", "not_reviewed") else None
            if entry["status"] not in ("valid", "not_reviewed"):
                entry.pop("review", None)
    selection = _read_json(folder / "selection.json") or {}
    deal_flags = {str(item.get("ticker")): item.get("deal_flag") for item in selection.get("names") or []}
    packets, peers = {}, {}
    for entry in artifact.get("names") or []:
        ticker = str(entry.get("ticker"))
        directory = folder / (_directory(selection, ticker))
        packet = _matching(directory / "packet.json", entry.get("packet_sha256"))
        if packet is not None:
            packets[ticker] = packet
        table = _matching(directory / "peers.json", entry.get("peers_sha256"))
        if table is not None:
            peers[ticker] = table
    comparison = None
    resolution_path = output_directory / f"baseline_resolution_research_{run_id}.json"
    if frozen and resolution_path.is_file():
        resolution = _read_json(resolution_path) or {}
        comparison = resolution.get("ai_review_comparison")
    html_name, _ = report_names(run_id, bool(artifact.get("dry_run")))
    return {
        "run_id": run_id,
        "frozen": frozen,
        "artifact": artifact,
        "packets": packets,
        "peers": peers,
        "deal_flags": deal_flags,
        "comparison": comparison,
        "report_available": frozen and (output_directory / html_name).is_file(),
    }


def summary_view(review_set: dict, queue_rows: dict[str, dict] | None = None) -> dict:
    """Counts, one line per name in screen order, and the data problems by field."""
    artifact = review_set["artifact"]
    queue_rows = queue_rows or {}
    counts = {key: 0 for key in (*VERDICTS, "failed", "awaiting", "not_prepared")}
    names = []
    problems: dict[str, list] = {}
    for position, entry in enumerate(artifact.get("names") or [], start=1):
        ticker = str(entry.get("ticker"))
        state = _state(entry)
        counts[state] = counts.get(state, 0) + 1
        review = entry.get("review") or {}
        packet = review_set["packets"].get(ticker) or {}
        row = queue_rows.get(ticker) or {}
        findings = [item for item in review.get("findings") or [] if isinstance(item, dict)]
        severity = {level: sum(1 for item in findings if item.get("severity") == level) for level in SEVERITIES}
        mismatches = 0
        for item in review.get("data_check") or []:
            if isinstance(item, dict) and item.get("agrees") is False:
                mismatches += 1
                field = str(item.get("field"))
                problems.setdefault(field, []).append({
                    "ticker": ticker,
                    "ours": item.get("ours"),
                    "filing": item.get("filing"),
                    "gap_percent": _gap(item.get("ours"), item.get("filing")),
                    "verdict": entry.get("verdict"),
                })
        names.append({
            "position": position,
            "ticker": ticker,
            "company_name": packet.get("company_name") or row.get("company_name"),
            "sector": packet.get("sector") or row.get("sector"),
            "state": state,
            "verdict": entry.get("verdict"),
            "deciding_reason": readable(review.get("deciding_reason")) or _state_note(entry),
            "severity": severity,
            "mismatches": mismatches,
            "deal_flag": _deal(review_set, ticker, packet).get("flag"),
            "research_rank": entry.get("research_rank") or packet.get("research_rank"),
            "score_v3": packet.get("score_v3", row.get("score_v3")),
            "in_research_baseline": entry.get("in_research_baseline"),
        })
    data_problems = [
        {
            "field": field,
            "label": field_label(field),
            "kind": field_kind(field),
            "count": len(rows),
            "rows": rows,
        }
        for field, rows in sorted(problems.items(), key=lambda item: (-len(item[1]), item[0]))
    ]
    return {
        **_header(review_set),
        "counts": counts,
        "reviewed": counts["clear"] + counts["caution"] + counts["avoid"],
        "names_with_mismatches": sum(1 for name in names if name["mismatches"]),
        "names": names,
        "data_problems": data_problems,
        "outcomes": _outcomes(review_set.get("comparison")),
    }


def name_view(review_set: dict, ticker: str, queue_row: dict | None = None) -> dict | None:
    """Everything the review says about one company, laid out for reading."""
    artifact = review_set["artifact"]
    entries = artifact.get("names") or []
    index = next((i for i, entry in enumerate(entries) if str(entry.get("ticker")).upper() == ticker.upper()), None)
    if index is None:
        return None
    entry = entries[index]
    ticker = str(entry.get("ticker"))
    review = entry.get("review") or {}
    packet = review_set["packets"].get(ticker) or {}
    row = queue_row or {}
    documents = {
        str(doc.get("sha256")): {
            "form": doc.get("form"), "filing_date": doc.get("filing_date"), "url": _sec_url(doc.get("url")),
        }
        for doc in entry.get("filings") or [] if doc.get("sha256")
    }
    findings = sorted(
        (item for item in review.get("findings") or [] if isinstance(item, dict)),
        key=lambda item: SEVERITY_ORDER.get(item.get("severity"), 3),
    )
    comparison = review.get("peer_comparison") or {}
    return {
        **_header(review_set),
        "ticker": ticker,
        "position": index + 1,
        "total": len(entries),
        "previous": str(entries[index - 1].get("ticker")) if index > 0 else None,
        "next": str(entries[index + 1].get("ticker")) if index + 1 < len(entries) else None,
        "company_name": packet.get("company_name") or row.get("company_name"),
        "sector": packet.get("sector") or row.get("sector"),
        "industry": packet.get("industry") or row.get("industry"),
        "country": packet.get("country") or row.get("country"),
        "currency": packet.get("pit_reporting_currency") or packet.get("currency"),
        "state": _state(entry),
        "verdict": entry.get("verdict"),
        "deciding_reason": readable(review.get("deciding_reason")) or _state_note(entry),
        "errors": [str(error) for error in entry.get("errors") or []],
        "in_research_baseline": entry.get("in_research_baseline"),
        "evidence_through": review.get("evidence_through"),
        "model": review.get("model"),
        "screen": {
            "research_rank": entry.get("research_rank") or packet.get("research_rank"),
            "score_v3": packet.get("score_v3", row.get("score_v3")),
            "v3_quintile": packet.get("v3_quintile", row.get("v3_quintile")),
            "screen_status": packet.get("screen_status", row.get("screen_status")),
            "market_cap": packet.get("pit_market_cap", row.get("pit_market_cap")),
            "figures": [
                {"field": field, "label": field_label(field), "kind": field_kind(field),
                 "value": packet.get(field, row.get(field))}
                for field in SCREEN_FIELDS
            ],
        },
        "data_check": [
            {
                "field": item.get("field"),
                "label": field_label(item.get("field")),
                "kind": field_kind(str(item.get("field"))),
                "ours": item.get("ours"),
                "filing": item.get("filing"),
                "agrees": item.get("agrees"),
                "gap_percent": _gap(item.get("ours"), item.get("filing")),
                **_citation(item.get("citation"), documents),
            }
            for item in review.get("data_check") or [] if isinstance(item, dict)
        ],
        "findings": [
            {
                "severity": item.get("severity"),
                "area": item.get("area"),
                "area_label": AREA_LABELS.get(str(item.get("area")), str(item.get("area")).replace("_", " ")),
                "text": readable(item.get("text")),
                **_citation(item.get("citation"), documents),
            }
            for item in findings
        ],
        "peer_comparison": {
            "discount_explained": comparison.get("discount_explained"),
            "label": DISCOUNT_LABELS.get(comparison.get("discount_explained")),
            "text": readable(comparison.get("text")),
            "metrics_cited": comparison.get("metrics_cited") or [],
        },
        "peers": _peer_view(review_set["peers"].get(ticker)),
        "bear_case": readable(review.get("bear_case")),
        "unanswered_questions": [readable(q) for q in review.get("unanswered_questions") or [] if isinstance(q, str)],
        "deal": _deal(review_set, ticker, packet),
        "filings": list(documents.values()),
    }


def _header(review_set: dict) -> dict:
    artifact = review_set["artifact"]
    frozen = review_set["frozen"]
    dry_run = bool(artifact.get("dry_run"))
    if not frozen:
        status = "Not frozen yet: reviews can still change and are not part of any test until frozen."
    elif dry_run:
        status = "Dry run: frozen, but not part of the forward test."
    else:
        status = "Frozen: judged by the forward-test rule in DECISIONS.md."
    models = artifact.get("models")
    if models is None:
        models = sorted({
            str(entry["review"]["model"]) for entry in artifact.get("names") or []
            if (entry.get("review") or {}).get("model")
        })
    return {
        "run_id": review_set["run_id"],
        "frozen": frozen,
        "dry_run": dry_run,
        "frozen_at": artifact.get("frozen_at"),
        "anchor_date": str(artifact.get("anchor_datetime") or "")[:10] or None,
        "checklist_version": artifact.get("checklist_version") or _common(artifact, "checklist_version"),
        "models": models,
        "status_note": status,
        "report_url": f"/ai-review/{review_set['run_id']}" if review_set.get("report_available") else None,
    }


def _common(artifact: dict, key: str) -> str | None:
    """The value the reviews themselves record, for a set not frozen yet."""
    values = sorted({
        str(entry["review"][key]) for entry in artifact.get("names") or []
        if (entry.get("review") or {}).get(key)
    })
    return ", ".join(values) or None


def _state(entry: dict) -> str:
    verdict = entry.get("verdict")
    if verdict in VERDICTS:
        return verdict
    status = entry.get("status")
    if status == "missing":
        return "not_prepared" if entry.get("prepare_status") not in ("ready", "no_periodic_report") else "awaiting"
    return "failed"


def _state_note(entry: dict) -> str | None:
    state = _state(entry)
    if state == "failed":
        return "This review failed validation and is not counted."
    if state == "awaiting":
        return "Prepared, but not reviewed yet."
    if state == "not_prepared":
        return "Its filings could not be prepared, so it was not reviewed."
    return None


def _deal(review_set: dict, ticker: str, packet: dict) -> dict:
    deal = packet.get("deal_filings") or {}
    flag = deal.get("flag") or review_set["deal_flags"].get(ticker)
    if not flag:
        return {"flag": None}
    forms = [
        {"form": item.get("form"), "filed": item.get("filed")}
        for key in ("deal_forms", "issuer_tender_forms", "merger_registration_forms")
        for item in deal.get(key) or []
    ]
    return {"flag": flag, "label": DEAL_LABELS.get(flag, str(flag)), "note": deal.get("note"), "forms": forms}


def _peer_view(table: dict | None) -> dict | None:
    if not table:
        return None
    metrics = [name for name in table.get("metrics") or [] if name != "market_cap_usd"]
    summary = table.get("summary") or {}
    return {
        "status": table.get("status"),
        "status_reason": table.get("status_reason"),
        "sic_description": table.get("sic_description"),
        "widened": table.get("widened"),
        "metrics": [
            {"field": name, "label": field_label(name), "kind": field_kind(name), **(summary.get(name) or {})}
            for name in ["market_cap_usd", *metrics]
        ],
        "peers": [
            {
                "ticker": peer.get("ticker"), "company_name": peer.get("company_name"), "group": peer.get("group"),
                "screen_status": peer.get("screen_status"),
                **{name: peer.get(name) for name in ["market_cap_usd", *metrics]},
            }
            for peer in table.get("peers") or []
        ],
    }


def _outcomes(comparison: dict | None) -> list[dict]:
    if not comparison:
        return []
    rows = []
    for label, measured in (comparison.get("horizons") or {}).items():
        groups = measured.get("by_verdict") or {}
        rows.append({
            "horizon": label,
            "by_verdict": {
                verdict: {
                    "resolved": (groups.get(verdict) or {}).get("resolved", 0),
                    "median_excess_percent": (groups.get(verdict) or {}).get("median_excess_percent"),
                }
                for verdict in ("clear", "caution", "avoid")
            },
            "rest_minus_avoid_median_percent": measured.get("rest_minus_avoid_median_percent"),
        })
    return rows


def _citation(citation: object, documents: dict) -> dict:
    if not isinstance(citation, dict):
        return {"quote": None, "source": None}
    return {"quote": citation.get("quote"), "source": documents.get(str(citation.get("sha256")))}


def _gap(ours: object, filing: object) -> float | None:
    """How far our figure is from the filing's, in percent of the filing's."""
    if isinstance(ours, bool) or isinstance(filing, bool):
        return None
    if not isinstance(ours, (int, float)) or not isinstance(filing, (int, float)) or filing == 0:
        return None
    return round(100.0 * (ours - filing) / abs(filing), 1)


def _sec_url(url: object) -> str | None:
    return str(url) if isinstance(url, str) and url.startswith("https://www.sec.gov/") else None


def _directory(selection: dict, ticker: str) -> str:
    for item in selection.get("names") or []:
        if str(item.get("ticker")) == ticker and item.get("directory"):
            return str(item["directory"])
    from src.ai_review import safe_name
    return safe_name(ticker)


def _matching(path: Path, expected: object) -> dict | None:
    """A JSON file, only when it is the one recorded with the review."""
    if not expected or not path.is_file():
        return None
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None
