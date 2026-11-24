"""Command-line options for full and controlled Discovery Engine runs."""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def parse_args(arguments: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse mutually exclusive universe-selection options."""
    parser = argparse.ArgumentParser(
        description="Analyze the Discovery Engine equity universe.",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--tickers",
        nargs="+",
        metavar="TICKER",
        help="analyze only these tickers from the configured universe",
    )
    selection.add_argument(
        "--limit",
        type=_positive_integer,
        metavar="COUNT",
        help="analyze only the first COUNT universe entries",
    )
    selection.add_argument(
        "--balanced-sample",
        type=_positive_integer,
        metavar="PER_COUNTRY",
        help="interleave up to PER_COUNTRY Canadian and U.S. listings",
    )
    selection.add_argument(
        "--recalibrate-run",
        metavar="RUN_ID",
        help="regenerate calibration artifacts from a completed saved run",
    )
    selection.add_argument(
        "--moonshot-run",
        metavar="RUN_ID",
        help="build the offline Moonshot Discovery shadow analysis",
    )
    selection.add_argument(
        "--calibrate-moonshot",
        metavar="RUN_ID",
        help="validate Moonshot scenarios and freeze a forward baseline",
    )
    selection.add_argument(
        "--research-run",
        metavar="RUN_ID",
        help="build research packets from a completed saved run",
    )
    selection.add_argument(
        "--audit-research",
        metavar="RUN_ID",
        help="audit saved research artifacts without network or AI calls",
    )
    selection.add_argument(
        "--finalize-research-review",
        metavar="RUN_ID",
        help="finalize an audited research run from its completed review CSV",
    )
    selection.add_argument(
        "--backtest-run",
        metavar="RUN_ID",
        help="replay technical scoring point-in-time for a completed run's universe",
    )
    selection.add_argument(
        "--freeze-research-baseline",
        metavar="RUN_ID",
        help="freeze a completed run's research queue as a forward-test cohort",
    )
    selection.add_argument(
        "--freeze-large-caps",
        metavar="RUN_ID",
        help="score a run's companies above $10B with the backtest's code and "
        "freeze a large-cap forward cohort (top 25 by improvement-v1)",
    )
    selection.add_argument(
        "--scorecard",
        action="store_true",
        help="pool every resolved forward cohort and apply each forward test's "
        "pre-registered rule (reads files only)",
    )
    selection.add_argument(
        "--market-context",
        metavar="RUN_ID",
        help="measure and export market conditions at a completed run's anchor "
        "(context only; never changes a score or rank)",
    )
    selection.add_argument(
        "--size-study",
        metavar="RUN_ID",
        help="score a --size-band backtest against the mid/large-cap rules in DECISIONS.md",
    )
    selection.add_argument(
        "--regime-study",
        metavar="RUN_ID",
        help="group a backtest's monthly results by market conditions (descriptive only)",
    )
    selection.add_argument(
        "--resolve-baselines",
        metavar="RUN_ID",
        help="measure a frozen Moonshot forward baseline against realized prices",
    )
    selection.add_argument(
        "--rescore-run",
        metavar="RUN_ID",
        help="reapply shadow models to a completed run from cached data, no provider calls",
    )
    selection.add_argument(
        "--monthly",
        action="store_true",
        help=(
            "run this month's research cycle: universe, discovery, index, "
            "Moonshot, calibration, baseline freeze, and due resolutions; "
            "rerun to continue an interrupted cycle"
        ),
    )
    selection.add_argument(
        "--survivorship-test",
        metavar="RUN_ID",
        help="bound the backtest's survivorship bias using SEC records of delisted companies",
    )
    selection.add_argument(
        "--screen-research",
        metavar="RUN_ID",
        help="test which signals rank names inside the Score v3 screen, on the run's backtest",
    )
    selection.add_argument(
        "--unscored-research",
        metavar="RUN_ID",
        help="compare the names Score v3 never scores with the screen, on the run's backtest",
    )
    selection.add_argument(
        "--ai-review-prepare",
        metavar="RUN_ID",
        help=(
            "write packets, SEC filings as text, and peer tables for the top "
            "names passing the v3 screen, for the AI review skill"
        ),
    )
    selection.add_argument(
        "--ai-review-check",
        metavar="RUN_ID",
        help="validate the AI reviews written so far for a run, without freezing",
    )
    selection.add_argument(
        "--ai-review-freeze",
        metavar="RUN_ID",
        help="validate a run's AI reviews and freeze them into one artifact (never overwritten)",
    )
    selection.add_argument(
        "--ai-review-report",
        metavar="RUN_ID",
        help="write a readable HTML and Markdown report of a run's frozen AI reviews",
    )
    selection.add_argument(
        "--test-v3-change",
        metavar="RUN_ID",
        help="paired backtest test of a proposed Score v3 change; needs --change",
    )
    selection.add_argument(
        "--index-run",
        metavar="RUN_ID",
        help="index a completed saved run into the local history database",
    )
    selection.add_argument(
        "--history-summary",
        action="store_true",
        help="show the local offline history database summary",
    )
    selection.add_argument(
        "--compare-runs",
        nargs=2,
        metavar=("OLDER_RUN_ID", "NEWER_RUN_ID"),
        help="compare two completed runs in the local history database",
    )
    selection.add_argument(
        "--ticker-history",
        metavar="TICKER",
        help="export one ticker's timeline across all indexed runs",
    )
    selection.add_argument(
        "--weekly-report",
        action="store_true",
        help="compare the latest compatible indexed runs and export a briefing",
    )
    selection.add_argument(
        "--dashboard",
        action="store_true",
        help="serve the local history and watchlist dashboard on loopback",
    )
    parser.add_argument(
        "--dashboard-port",
        type=_port,
        default=8765,
        metavar="PORT",
        help="loopback port for --dashboard (default: 8765)",
    )
    parser.add_argument(
        "--top",
        type=_positive_integer,
        metavar="COUNT",
        help="research or prepare only the top COUNT selected candidates",
    )
    parser.add_argument(
        "--collect-market-risk",
        action="store_true",
        help="collect cached price/share evidence for --moonshot-run",
    )
    parser.add_argument(
        "--moonshot-limit",
        type=_positive_integer,
        metavar="COUNT",
        help="collect market-risk evidence for only the first COUNT Moonshot names",
    )
    parser.add_argument(
        "--cycle",
        metavar="LABEL",
        help="monthly cycle label such as 2026-11 (default: the current or unfinished cycle)",
    )
    parser.add_argument(
        "--rehearsal",
        action="store_true",
        help=(
            "with --monthly: rehearse the whole cycle on a small sample in an "
            "isolated folder under data/rehearsal; nothing touches real records"
        ),
    )
    parser.add_argument(
        "--rehearsal-size",
        type=_positive_integer,
        metavar="PER_COUNTRY",
        default=25,
        help="names per country in a --rehearsal (default 25)",
    )
    parser.add_argument(
        "--skip-universe",
        action="store_true",
        help="use the existing universe files instead of rebuilding them during --monthly",
    )
    parser.add_argument(
        "--rescore-into",
        metavar="NEW_RUN_ID",
        help="with --rescore-run, rescore a copy saved under this run ID and leave the original untouched",
    )
    parser.add_argument(
        "--refresh-fundamentals",
        action="store_true",
        help="recompute cached point-in-time fundamentals during --rescore-run",
    )
    parser.add_argument(
        "--change",
        metavar="JSON",
        help=(
            "for --test-v3-change: signal changes, e.g. "
            "'{\"momentum_long\": null, \"pit_fcf_yield\": 20}'"
        ),
    )
    parser.add_argument(
        "--size-band",
        choices=("small", "mid", "large"),
        help=(
            "for --backtest-run or --size-study: the market-cap band to replay "
            "(small is the live universe, $10M-$1B; mid $1B-$10B; large above $10B)"
        ),
    )
    parser.add_argument(
        "--no-liquidity-floor",
        action="store_true",
        help="for --backtest-run: a control that keeps names below the liquidity floor",
    )
    parser.add_argument(
        "--static-universe",
        action="store_true",
        help=(
            "for --backtest-run: a control that replays today's universe at every "
            "date instead of choosing each month's universe by that month's market cap"
        ),
    )
    parser.add_argument(
        "--backtest-limit",
        type=_positive_integer,
        metavar="COUNT",
        help="backtest only the first COUNT eligible tickers (alphabetical)",
    )
    parser.add_argument(
        "--with-fundamentals",
        action="store_true",
        help="add point-in-time SEC XBRL fundamentals to --backtest-run (U.S. filers)",
    )
    parser.add_argument(
        "--baseline",
        choices=["moonshot", "research", "large_cap", "all"],
        default="all",
        help="which frozen baseline --resolve-baselines should measure",
    )
    parser.add_argument(
        "--collect-prices",
        action="store_true",
        help="refresh price history for --resolve-baselines instead of using cache only",
    )
    parser.add_argument(
        "--with-insiders",
        action="store_true",
        help="add point-in-time Form 4 insider signals to --backtest-run (U.S. filers)",
    )
    parser.add_argument(
        "--balanced-research",
        type=_positive_integer,
        metavar="PER_COUNTRY",
        help="research up to PER_COUNTRY selected Canadian and U.S. candidates",
    )
    parser.add_argument(
        "--collect-sources",
        action="store_true",
        help="collect cached primary-source evidence for research packets",
    )
    parser.add_argument(
        "--source-manifest",
        metavar="PATH",
        help="attach curated, hashed evidence from a local JSON manifest",
    )
    parser.add_argument(
        "--canadian-source-manifest",
        metavar="PATH",
        help="fetch allowlisted Canadian issuer-primary URLs from a local manifest",
    )
    parser.add_argument(
        "--synthesize",
        action="store_true",
        help="generate validated cited briefs from attached evidence",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="freeze AI reviews as a dry run, outside the forward test",
    )
    args = parser.parse_args(arguments)
    if args.dry_run and args.ai_review_freeze is None:
        parser.error("--dry-run requires --ai-review-freeze")
    if args.dashboard_port != 8765 and not args.dashboard:
        parser.error("--dashboard-port requires --dashboard")
    if args.top is not None and args.research_run is None and args.ai_review_prepare is None:
        parser.error("--top requires --research-run or --ai-review-prepare")
    if args.collect_market_risk and args.moonshot_run is None:
        parser.error("--collect-market-risk requires --moonshot-run")
    if args.moonshot_limit is not None and not args.collect_market_risk:
        parser.error("--moonshot-limit requires --collect-market-risk")
    if args.cycle is not None and not args.monthly:
        parser.error("--cycle requires --monthly")
    if args.rehearsal and not args.monthly:
        parser.error("--rehearsal requires --monthly")
    if args.skip_universe and not args.monthly:
        parser.error("--skip-universe requires --monthly")
    if args.rescore_into and args.rescore_run is None:
        parser.error("--rescore-into requires --rescore-run")
    if args.refresh_fundamentals and args.rescore_run is None:
        parser.error("--refresh-fundamentals requires --rescore-run")
    if args.backtest_limit is not None and args.backtest_run is None:
        parser.error("--backtest-limit requires --backtest-run")
    if args.test_v3_change and not args.change:
        parser.error("--test-v3-change requires --change")
    if args.change and not args.test_v3_change:
        parser.error("--change requires --test-v3-change")
    if args.no_liquidity_floor and args.backtest_run is None:
        parser.error("--no-liquidity-floor requires --backtest-run")
    if args.static_universe and args.backtest_run is None:
        parser.error("--static-universe requires --backtest-run")
    if args.size_band and args.backtest_run is None and getattr(args, "size_study", None) is None:
        parser.error("--size-band requires --backtest-run or --size-study")
    if args.size_band and args.size_band != "small" and args.static_universe:
        parser.error("--size-band needs the point-in-time universe; drop --static-universe")
    if args.with_fundamentals and args.backtest_run is None:
        parser.error("--with-fundamentals requires --backtest-run")
    if args.with_insiders and args.backtest_run is None:
        parser.error("--with-insiders requires --backtest-run")
    if args.collect_prices and args.resolve_baselines is None:
        parser.error("--collect-prices requires --resolve-baselines")
    if args.baseline != "all" and args.resolve_baselines is None:
        parser.error("--baseline requires --resolve-baselines")
    if args.balanced_research is not None and args.research_run is None:
        parser.error("--balanced-research requires --research-run")
    if args.top is not None and args.balanced_research is not None:
        parser.error("--top and --balanced-research cannot be combined")
    if (
        args.collect_sources or args.source_manifest or args.canadian_source_manifest
    ) and args.research_run is None:
        parser.error("source options require --research-run")
    if args.synthesize and args.research_run is None:
        parser.error("--synthesize requires --research-run")
    if args.synthesize and not (
        args.collect_sources or args.source_manifest or args.canadian_source_manifest
    ):
        parser.error(
            "--synthesize requires --collect-sources, --source-manifest, "
            "or --canadian-source-manifest"
        )
    return args


def _port(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be between 1 and 65535")
    return port


def select_universe(
    universe: list[dict],
    tickers: list[str] | None = None,
    limit: int | None = None,
    balanced_sample: int | None = None,
) -> list[dict]:
    """Select a reproducible subset while retaining universe metadata."""
    selections = sum(
        value is not None for value in (tickers, limit, balanced_sample)
    )
    if selections > 1:
        raise ValueError("ticker, limit, and balanced sample options cannot be combined")

    if balanced_sample is not None:
        if (
            isinstance(balanced_sample, bool)
            or not isinstance(balanced_sample, int)
            or balanced_sample < 1
        ):
            raise ValueError("balanced sample must be a positive integer")
        by_country = {
            country: [
                item
                for item in universe
                if str(item.get("country", "")).upper() == country
            ][:balanced_sample]
            for country in ("CA", "US")
        }
        selected = []
        for index in range(max(len(group) for group in by_country.values())):
            for country in ("CA", "US"):
                if index < len(by_country[country]):
                    selected.append(by_country[country][index])
        return selected

    if limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        return universe[:limit]

    if tickers is None:
        return universe

    lookup = {
        str(item["ticker"]).strip().upper(): item
        for item in universe
    }
    requested = list(dict.fromkeys(
        str(ticker).strip().upper()
        for ticker in tickers
        if str(ticker).strip()
    ))
    missing = [ticker for ticker in requested if ticker not in lookup]

    if missing:
        raise ValueError(
            "Tickers not found in the configured universe: "
            + ", ".join(missing)
        )

    return [lookup[ticker] for ticker in requested]


def _positive_integer(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error

    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")

    return number
