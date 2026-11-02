# Crypto Discovery Engine: Feasibility Brief

Status: proposed on 2026-11-02, not started. This is the starting point for
the session that runs the study. It lives in the stock engine's repo for now.
The crypto work itself belongs in a **new, separate repository**.

## The question

Can free, public data rank liquid crypto tokens well enough to beat simply
holding Bitcoin, by a margin that survives the same tests the stock engine had
to pass?

The answer may be no. The study is built to reach that answer cheaply. Nothing
beyond the data audit and the signal backtest gets built until a signal
passes the gates below.

## What carries over from the stock engine

Copy these as patterns into the new repo. Do not import them, so neither
project can break the other.

| Stock engine | Use in crypto |
|---|---|
| `src/data_sources/cached_source.py`, `src/evidence.py` `HttpCache` | Disk cache with time limits, read regardless of age when replaying |
| `src/data_sources/sec_pacing.py` | One shared request pacer per data source |
| Retry and cooldown layer (see ARCHITECTURE.md, Data Engine) | Same, per provider |
| `src/run_state.py` | Resumable runs with an input fingerprint |
| `src/backtest.py`, `src/screen_research.py` (`_windows`, `classify`, `_yearly`) | Spearman IC per period, Newey-West t, fit/holdout windows, the two-window rule, year-by-year sign checks |
| `src/research_baseline.py`, `src/baseline_resolution.py` | Frozen forward cohorts and their resolution, used only if the study passes |
| `src/dashboard.py` and its assets | Screen-style dashboard, used only if the study passes |

The habits carry over too. Test before trusting. Use medians and ranks, not
means. Fix the rules before looking at the holdout. Forward-test anything
found after peeking. Trace every gap to a cause.

## What does not carry over

Most tokens have no revenue, no earnings and no regulator-grade filings. The
closest analogs:

- **Token supply growth, the analog of share dilution.** Dilution was one of
  the stock engine's most reliable signals (see DECISIONS.md, fundamentals
  findings). For tokens it means emissions plus scheduled unlocks of team and
  investor allocations.
- **Price-to-fees, the analog of price-to-sales.** It applies only to protocols
  that collect fees: lending, exchanges, and blockchains (L1/L2).
- **Price and activity signals.** Momentum, size, liquidity and volatility, plus
  on-chain activity (active addresses, transaction counts) where it exists.
  Published research (Liu, Tsyvinski and Wu, "Common Risk Factors in
  Cryptocurrency", 2022) found market, size and momentum explain most
  differences in returns between coins. Treat that as the prior to beat, not
  as a result to assume.

## Phase 1: data audit

Deliverable: `DATA_AUDIT.md` in the new repo, with counts and a go/no-go for
each item. The figures below were found by a web search on 2026-11-02. They come
partly from third parties, and the audit must check each one against the
source.

1. **Price and volume history, including dead tokens.**
   - CoinGecko's free (Demo) API is limited to the past 365 days of history,
     which is too short for a backtest. Full history needs a paid plan, and
     paying needs the user's OK.
   - Binance's bulk public data (`data.binance.vision`, from the
     `binance/binance-public-data` repo) offers daily klines for all symbols.
     **Check whether files remain for delisted pairs.** If they do, this is the
     best free survivorship-aware source.
   - Coinbase and Kraken public candles can confirm prices and fill gaps.
   - Gate: rebuild each month-end's tradeable universe for at least 5 years,
     with delisted tokens included. If that isn't possible, bound the bias the
     way `src/survivorship.py` did for stocks: estimate what dead tokens would
     do to each group comparison.
2. **Identity.** Tickers are reused and tokens migrate or rebrand. Key every
   token by a stable ID (a CoinGecko ID, or the chain plus contract address),
   never by ticker. Record migrations as one continuous history.
3. **Volume you can trust.** Many exchanges inflate volume with wash trading.
   Build the liquidity floor from a fixed list of reputable exchanges only,
   such as Binance spot, Coinbase and Kraken. Report how many tokens clear
   floors of $1M, $5M and $10M daily volume at each month-end.
4. **Supply history.**
   - Circulating supply over time comes from market cap divided by price
     (CoinGecko), or from Coin Metrics' free community API. That API is
     non-commercial and covers major assets only; check which.
   - Unlock schedules come from DefiLlama emissions. Its official docs say the
     free tier includes unlocks, while its Python SDK marks emissions as Pro,
     so test the endpoint itself.
   - Gate: a usable supply history for most of the liquid universe.
5. **Fees and revenue.**
   - DefiLlama's free tier has fee and revenue overviews by protocol. Check how
     far back the history goes.
   - **Check whether past values get revised.** DefiLlama backfills and
     corrects its data, so a value seen today may not be what was knowable
     then. This is the same point-in-time problem the SEC filing dates solved
     for stocks.
   - Map protocols to tokens, since some protocols have no token or several.
6. **Exclusions.** Stablecoins; wrapped, bridged and liquid-staking copies of
   another token (the duplicate-listing problem again); and tokens with under
   12 months of history at the month-end. Report the counts removed.

**Go/no-go:** continue only if a survivorship-aware (or bounded) monthly
universe of at least ~150 liquid tokens exists for at least 5 years.

## Phase 2: signal backtest

Fix the signal list and rules before running it. Record them in the new
repo's DECISIONS.md first.

- **Universe:** each UTC month-end's liquid, non-excluded tokens from Phase 1.
- **Return measure:**
  - Primary: forward return minus Bitcoin's.
  - Secondary: forward return minus the equal-weight universe's.
- **Horizons:** 1M, 3M and 6M. Newey-West lags of 0, 2 and 5.
- **Windows:**
  - Fit window: 2018-01 to 2021-12.
  - Holdout: 2022-01 onward.
  - The holdout has few independent 6M periods, so also check the sign year
    by year.
- **Signals:**
  - Momentum over 1, 3, 6 and 12 months. Also 12 months skipping the latest
    month.
  - Size (market cap).
  - Liquidity (trusted volume).
  - Volatility.
  - Distance from the 12-month high.
  - Supply growth over 3 and 12 months.
  - Upcoming unlocks as a share of supply, if Phase 1 found the data.
  - Price-to-fees and fee growth, in the fee-earning subset only.
- **The two-window rule:** the same as `src/screen_research.py`. A signal
  separates only if it has the same sign with |t| ≥ 2 in both windows.
- **Report:**
  - Quintile medians, not means. Crypto returns are extremely skewed.
  - Win rates against Bitcoin.
  - The survivorship bound.
- **Test subsets separately.** Example: fee-earning protocols against the
  rest, not mixed together. The stock engine's never-scored study found that
  mixed groups produce false signals.

**Go/no-go:** continue only if at least one signal passes the two-window rule
against Bitcoin and keeps its sign under the survivorship bound.

## Phase 3: only if Phase 2 passes

Build the following:
- a composite score;
- a pass/fail screen like the stock engine's;
- a monthly cycle with frozen forward cohorts;
- a pre-registered forward-test rule;
- the dashboard.

Judge the screen forward, as with defensive-v1, before trusting it.

## Guard rails

- **Read-only public data.** No exchange accounts, no API keys with trading
  permission, no wallet connections. The engine never trades.
- **Paid data only with the user's OK.** Name the plan, its price and what it
  would settle before paying.
- **Secrets stay in a gitignored `.env`.** Any API keys or contact strings live
  there, and are never printed or committed.
- **Keep the projects independent.** Nothing in the stock engine changes for
  this study.
- **No AI review yet.** Token documents (whitepapers, project sites, governance
  forums) are not regulator-grade sources the way SEC filings are. Revisit
  after Phase 3, if it is reached.

## Expectations

- **Results will swing with market regimes more than stock results did.**
  2018 and 2022 were deep bear markets, and most tokens move with Bitcoin.
- **A likely honest outcome is "momentum, and avoid heavy supply growth"**,
  rather than a valuation edge.
- **"No edge beyond holding Bitcoin" is a valid result.** If that is what the
  data shows, the study should stop there.

## Open decisions for the user

- The new repository's name.
- Whether to pay for one month of a data plan if the free sources fail the
  survivorship gate.
- Whether Bitcoin alone is the benchmark, or Bitcoin and Ether.

## Sources checked on 2026-11-02

- [CoinGecko API plans](https://www.coingecko.com/en/api/pricing)
- [CoinGecko market chart docs](https://docs.coingecko.com/demo/reference/coins-id-market-chart.md)
- [Binance public data](https://github.com/binance/binance-public-data/)
- [DefiLlama API tiers](https://docs.llama.fi/pro-api)
- [defillama-sdk](https://pypi.org/project/defillama-sdk/)
