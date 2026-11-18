import json
from pathlib import Path
import tempfile
import unittest

from src.data_sources.sec_xbrl_source import (
    COMPANY_FACTS_URL,
    TICKER_MAP_URL,
    SecXbrlSource,
    compact_company_facts,
)


def _payload():
    return {
        "cik": 1234,
        "entityName": "Test Corp",
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [
                    {"start": "2025-01-01", "end": "2025-03-31", "filed": "2025-05-01",
                     "form": "10-Q", "fy": 2025, "fp": "Q1", "val": 100},
                    {"start": "2025-01-01", "end": "2025-03-31", "filed": "2025-05-01",
                     "form": "10-Q", "fy": 2025, "fp": "Q1", "val": 100},
                    {"end": "2025-03-31", "filed": "2025-05-01", "val": 5},
                    {"start": "2025-04-01", "end": "2025-06-30", "filed": "2025-08-01",
                     "form": "10-Q", "fy": 2025, "fp": "Q2", "val": "bad"},
                ]}},
                "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                    {"start": "2025-04-01", "end": "2025-06-30", "filed": "2025-08-01",
                     "form": "10-Q", "fy": 2025, "fp": "Q2", "val": 110},
                ]}},
                "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [
                    {"end": "2025-06-30", "filed": "2025-08-01", "form": "10-Q", "val": 900},
                    {"start": "2025-01-01", "end": "2025-06-30", "filed": "2025-08-01", "val": 1},
                ]}},
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {"units": {"shares": [
                    {"end": "2025-07-31", "filed": "2025-08-01", "form": "10-Q", "val": 5000},
                ]}},
            },
        },
    }


class CompactionTests(unittest.TestCase):
    def test_keeps_configured_concepts_with_alias_provenance(self):
        extract = compact_company_facts(_payload(), "test")

        self.assertEqual(extract["ticker"], "TEST")
        self.assertEqual(extract["cik"], "1234")
        revenue = extract["facts"]["revenue"]
        self.assertEqual([row["val"] for row in revenue], [100.0, 110.0])
        self.assertEqual(revenue[0]["tag"], "us-gaap:Revenues")
        self.assertEqual(
            revenue[1]["tag"],
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        )
        self.assertEqual(extract["tags_found"]["revenue"], [
            "us-gaap:Revenues",
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        ])
        # Instant facts reject duration rows and vice versa.
        self.assertEqual([row["val"] for row in extract["facts"]["cash"]], [900.0])
        self.assertIsNone(extract["facts"]["cash"][0]["start"])
        self.assertEqual(extract["facts"]["shares_outstanding"][0]["val"], 5000.0)
        self.assertEqual(extract["facts"]["net_income"], [])

    def test_handles_malformed_payloads(self):
        self.assertEqual(compact_company_facts({}, "X")["facts"]["revenue"], [])
        self.assertEqual(compact_company_facts([], "X")["cik"], "")


class FakeFetcher:
    def __init__(self):
        self.urls = []

    def __call__(self, url, headers):
        self.urls.append((url, headers["User-Agent"]))
        if url == TICKER_MAP_URL:
            return json.dumps({
                "0": {"cik_str": 1234, "ticker": "TEST", "title": "Test Corp"},
                "1": {"cik_str": 99, "ticker": "OTHER", "title": "Other"},
            }).encode("utf-8")
        if url == COMPANY_FACTS_URL.format(cik="0000001234"):
            return json.dumps(_payload()).encode("utf-8")
        raise AssertionError(f"unexpected url {url}")


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.fetcher = FakeFetcher()
        self.now = [1_000_000.0]
        self.source = SecXbrlSource(
            user_agent="Discovery Engine test@example.com",
            cache_directory=Path(self.directory.name),
            ttl_hours=1,
            request_interval_seconds=0,
            fetcher=self.fetcher,
            clock=lambda: self.now[0],
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_requires_contact_user_agent(self):
        with self.assertRaises(ValueError):
            SecXbrlSource(user_agent="anonymous", cache_directory=Path(self.directory.name))

    def test_maps_tickers_and_caches_compact_extracts(self):
        extract = self.source.get_company_facts("test")

        self.assertEqual(extract["ticker"], "TEST")
        self.assertEqual([row["val"] for row in extract["facts"]["revenue"]], [100.0, 110.0])
        self.assertEqual(len(self.fetcher.urls), 2)
        self.assertTrue(all(agent.endswith("test@example.com") for _, agent in self.fetcher.urls))
        self.assertEqual(self.source.stats.requests, 2)

        again = self.source.get_company_facts("TEST")
        self.assertEqual(again["facts"], extract["facts"])
        self.assertEqual(len(self.fetcher.urls), 2)
        self.assertEqual(self.source.stats.hits, 1)
        # Cached files hold the compact extract, not the raw response.
        cached_files = [p for p in Path(self.directory.name).iterdir() if p.suffix == ".json"]
        self.assertEqual(len(cached_files), 2)
        self.assertTrue(all(p.stat().st_size < 4000 for p in cached_files))

    def test_expired_cache_refetches(self):
        self.source.get_company_facts("TEST")
        self.now[0] += 2 * 3600
        self.source.get_company_facts("TEST")
        # The ticker map stays in memory; only the extract expires on disk.
        self.assertEqual(self.source.stats.expired, 1)
        self.assertEqual(len(self.fetcher.urls), 3)

    def test_prefetch_skips_cached_names_and_counts_failures(self):
        self.source.get_company_facts("TEST")
        before = len(self.fetcher.urls)
        counts = self.source.prefetch(["test", "TEST", "NOPE"], workers=2)
        self.assertEqual(counts, {"requested": 2, "cached": 1, "fetched": 0, "failed": 1})
        self.assertEqual(len(self.fetcher.urls), before)  # nothing refetched

    def test_prefetch_fetches_what_is_missing(self):
        seen = []
        counts = self.source.prefetch(["TEST"], progress=lambda *args: seen.append(args))
        self.assertEqual(counts["fetched"], 1)
        self.assertIsNotNone(self.source.get_cached_company_facts("TEST"))
        self.assertEqual(seen, [("sec-facts-prefetch", 1, 1, "TEST")])

    def test_weighted_average_shares_are_extracted(self):
        payload = _payload()
        payload["facts"]["us-gaap"]["WeightedAverageNumberOfSharesOutstandingBasic"] = {"units": {"shares": [
            {"start": "2026-04-01", "end": "2026-06-30", "filed": "2026-08-01", "form": "10-Q",
             "fy": 2026, "fp": "Q2", "val": 4321},
        ]}}
        extract = compact_company_facts(payload, "TEST")
        self.assertEqual(extract["facts"]["weighted_average_shares"][0]["val"], 4321.0)
        self.assertEqual(extract["facts"]["weighted_average_shares"][0]["start"], "2026-04-01")

    def test_debt_tags_reach_total_debt(self):
        # UEIC and TTEC: debt reported only under credit-line tags, which the
        # extract used to drop, so both showed zero debt.
        from datetime import date
        from src.fundamentals_pit import FundamentalHistory

        payload = _payload()
        balance = {"end": "2025-06-30", "filed": "2025-08-01", "form": "10-Q"}
        payload["facts"]["us-gaap"].update({
            "LinesOfCreditCurrent": {"units": {"USD": [{**balance, "val": 20}]}},
            "LongTermLineOfCredit": {"units": {"USD": [{**balance, "val": 855}]}},
            "OperatingLeaseLiability": {"units": {"USD": [{**balance, "val": 9}]}},
        })
        extract = compact_company_facts(payload, "TEST")
        self.assertEqual(extract["tags_found"]["debt_current_parts"], ["us-gaap:LinesOfCreditCurrent"])
        signals = FundamentalHistory(extract).signals_as_of(date(2025, 9, 1))
        self.assertEqual(signals["pit_total_debt"], 875.0)  # leases are not debt
        self.assertEqual(signals["pit_debt_coverage"], "components")
        self.assertEqual(signals["pit_net_cash"], 900.0 - 875.0)

    def test_tags_from_the_november_review_reach_the_signals(self):
        # CCLD (plain Cash, OtherLoansPayable), TRTX (DebtInstrumentCarryingAmount
        # above LongTermDebt) and UTMD (ProfitLoss with no NetIncomeLoss).
        from datetime import date
        from src.fundamentals_pit import FundamentalHistory

        balance = {"end": "2025-06-30", "filed": "2025-08-01", "form": "10-Q"}
        quarters = [
            ("2024-07-01", "2024-09-30", "2024-11-01"),
            ("2024-10-01", "2024-12-31", "2025-02-15"),
            ("2025-01-01", "2025-03-31", "2025-05-01"),
            ("2025-04-01", "2025-06-30", "2025-08-01"),
        ]

        def payload(extra):
            raw = _payload()
            del raw["facts"]["us-gaap"]["CashAndCashEquivalentsAtCarryingValue"]
            raw["facts"]["us-gaap"].update(extra)
            return FundamentalHistory(compact_company_facts(raw, "TEST")).signals_as_of(
                date(2025, 9, 1),
            )

        ccld = payload({
            "Cash": {"units": {"USD": [{**balance, "val": 4.6}]}},
            "OtherLoansPayable": {"units": {"USD": [{**balance, "val": 37.3}]}},
        })
        self.assertEqual(ccld["pit_cash"], 4.6)
        self.assertEqual(ccld["pit_total_debt"], 37.3)
        self.assertAlmostEqual(ccld["pit_net_cash"], -32.7)

        ccld_split = payload({
            "Cash": {"units": {"USD": [{**balance, "val": 4.6}]}},
            "OtherLoansPayableCurrent": {"units": {"USD": [{**balance, "val": 10.6}]}},
            "OtherLoansPayableLongTerm": {"units": {"USD": [{**balance, "val": 26.7}]}},
        })
        self.assertAlmostEqual(ccld_split["pit_total_debt"], 37.3)

        trtx = payload({
            "CashAndCashEquivalentsAtCarryingValue": {"units": {"USD": [{**balance, "val": 70}]}},
            "LongTermDebt": {"units": {"USD": [{**balance, "val": 3382}]}},
            "DebtInstrumentCarryingAmount": {"units": {"USD": [{**balance, "val": 4198}]}},
        })
        self.assertEqual(trtx["pit_total_debt"], 4198.0)

        utmd = payload({"ProfitLoss": {"units": {"USD": [
            {"start": start, "end": end, "filed": filed, "form": "10-Q", "val": 2.5}
            for start, end, filed in quarters
        ]}}})
        self.assertEqual(utmd["pit_net_income_ttm"], 10.0)

        # NetIncomeLoss still wins when both are reported.
        both = payload({
            "ProfitLoss": {"units": {"USD": [
                {"start": start, "end": end, "filed": filed, "form": "10-Q", "val": 3}
                for start, end, filed in quarters
            ]}},
            "NetIncomeLoss": {"units": {"USD": [
                {"start": start, "end": end, "filed": filed, "form": "10-Q", "val": 2}
                for start, end, filed in quarters
            ]}},
        })
        self.assertEqual(both["pit_net_income_ttm"], 8.0)

    def test_unmapped_ticker_raises_lookup_error(self):
        self.assertIsNone(self.source.cik_for("NOPE"))
        with self.assertRaises(LookupError):
            self.source.get_company_facts("NOPE")


if __name__ == "__main__":
    unittest.main()
