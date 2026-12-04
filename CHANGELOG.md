# Changelog

## v0.4 Platform (in progress)

- Added an offline-first `--backtest-run` command that replays the configured
  technical scoring functions point-in-time at historical month-ends
- Added Spearman information coefficients, score-quantile spreads, top-N
  excess returns, hit rates, turnover, and compounded top-N comparisons
  against country benchmarks at 1M, 3M, 6M, and 1Y horizons
- Added `config/backtest.json` so validation settings never alter the run
  fingerprint used for resume compatibility
- Added deterministic backtest JSON, per-period CSV, compressed observation,
  and Markdown artifacts with explicit survivorship and static-factor caveats
- Recorded backtest provenance in the run manifest without changing scores
- Added shadow Score v2: point-in-time long/medium momentum, trailing-high
  proximity, volatility, volume trend, and one-month reversal raw signals
- Added a cross-sectional percentile pass that ranks each signal across the
  run, within sector when the group is large enough, and blends the
  percentiles into a 0-100 score with confidence, rank, and explanations
- Kept Score v2 entirely separate from official Discovery Scores and ranks
- Added Score v2 to backtest composites so v1 and v2 are compared on
  identical periods, horizons, and universes
- Added a paced, compact-cached SEC XBRL company-facts source that keeps only
  the concepts Discovery Engine derives signals from, with filing dates
- Added point-in-time fundamental derivation: direct and differenced
  quarterly flows, restatement-aware lookups, TTM growth, revenue
  acceleration, margin levels and trends, cash conversion, net cash,
  dilution, and market-cap ratios as of any calendar date
- Added `--with-fundamentals` to `--backtest-run` so U.S. fundamental signals
  are evaluated at each historical month-end using only prior filings
- Added median, win-rate, and 2%-trimmed-mean statistics per score quantile
  and median excess for top-N selections, because mean excess returns in
  this universe are dominated by a few extreme rebounds
- Added `--freeze-research-baseline` to freeze a completed run's research
  queue as an immutable forward-test cohort for Score v3, labelled into
  cohorts carved from the v3-scored population: the top of the queue and
  the top quintile against the bottom quintile and the names v3's filters
  excluded, anchored on the run's completion date
- Refused to overwrite an existing research baseline, since a baseline
  that can be rewritten proves nothing
- Reconciled point-in-time market capitalisation against an independently
  sourced figure, because a filing's share count and the traded price are
  denominated differently whenever an ADS bundles ordinary shares or a
  reverse split falls between the filing and the price, which silently
  scaled every valuation ratio by that factor for 2.9% of names
- Recorded which source each market capitalisation came from in
  `pit_market_cap_basis`, and dropped the year-over-year share ratio when it
  spans the same unit break
- Stopped deriving valuation ratios with no price at all, so a name nobody
  can price cannot reach the top of the queue on fundamentals alone
- Required registrant names to agree exactly once reduced, or share at least
  two meaningful tokens, after stopword removal collapsed "Q2 Holdings,
  Inc." to one token and let a pre-revenue explorer inherit a fintech's
  revenue and share count
- Added `--refresh-fundamentals` to `--rescore-run` so a fix to how a signal
  is derived reaches saved runs from cached extracts, clearing rows whose
  source no longer resolves rather than keeping a number with no provenance
- Fell back to cached statements when a cached SEC extract exists but holds
  no usable facts, matching what the live run does
- Restated reported share counts into the price series' split-adjusted basis,
  because 22% of month-end observations in the ten-year window have a split
  after them and a chronic reverse-splitter's historical market cap was
  overstated by up to twelve orders of magnitude, driving its sales yield to
  zero on the strength of a future event
- Read split events from the same price frame as the closes, so cached prices
  and the events that restate them can never disagree
- Measured share-count change on a single basis, so a reverse split no longer
  reads as dilution and chronic diluters stop escaping v3's dilution filter
- Flagged share facts with a split between their period end and their filing
  as `pit_split_ambiguous` instead of guessing whether the filing restated
- Added `split_adjust_shares` to the backtest configuration so the correction
  can be measured against a control on the same universe
- Added `--monthly`, which runs the universe rebuild, discovery, indexing,
  Moonshot collection and calibration, research-baseline freeze, and
  resolution of newly matured baselines as one resumable cycle with a
  per-cycle state file and a Markdown cycle report
- Mixed the cycle label into the discovery fingerprint, so an unchanged
  universe and configuration can no longer resume last month's run
- Stopped resuming compatible runs last updated more than 72 hours ago, which
  previously let a month-old run that finished with one provider error come
  back as a new run with that single row retried
- Withheld the baseline freeze when more than 2% of a run's rows are provider
  errors, so a rate-limit episode cannot make a gap permanent
- Warned when the TMX workbook behind the Canadian universe is more than 45
  days old
- Added Score v3.1 as a forward-test challenger: v3.0 without long momentum,
  FCF margin, and the operating-margin weight, scored beside v3.0 on every run
  and frozen into every research baseline, without ever ordering the queue
- Added a model comparison to baseline resolution: each frozen score's rank
  correlation and quintile ladder per horizon, and a head-to-head on the names
  every compared model scored
- Added `python -m src.monthly_schedule` to register the cycle as a Windows
  scheduled task: 02:00 on the 16th with daily retries through the 22nd, as
  the current user with no stored password or elevation, starting next month
  when registered inside the window
- Added `scripts/run_monthly.cmd`, which logs each attempt to
  `data/runs/monthly/logs/` because scheduled tasks discard console output
- Asked Windows not to idle-sleep while a cycle runs; no power settings change
- Pointed the stale-TMX warning at the page the workbook is downloaded from;
  the download itself stays manual because TMX's robots.txt disallows
  automated fetching of the workbook's path
- Chose each month's backtest universe by that month's market cap, by default,
  adding names filtered today only for size; `--static-universe` keeps today's
  universe as a control
- Added `--survivorship-test`, which bounds the remaining survivorship bias
  with EDGAR delisting notices, exit filings, and company facts by CIK
- Added an SEC filings source for the form index, per-company submissions, and
  company facts by CIK with public float
- Corrected the excluded-versus-scored mean comparison, which had counted every
  unscored name as excluded
- Score v3.2: replaced net insider buying over 180 days with insider purchases
  over 12 months, after a pre-stated paired test on the point-in-time universe
- Retired the v3.1 challenger and made v3.0 the challenger, in a generic
  `score_v3_challenger` slot, so forward cohorts test the insider change
- Labelled research baselines with the version of the model that produced
  their scores, instead of a separately configured version
- Applied the configured $250,000 liquidity floor, which was defined but never
  read: shadow models rank only tradeable names, the research queue lists the
  rest last as `below_liquidity_floor`, and the backtest drops them at each
  month-end (`--no-liquidity-floor` for the control)
- Recorded each scored row's 30-day average dollar volume
- Added `--test-v3-change` to run the paired test behind past weight decisions
- Kept live insider signals current by reading each company's own Form 4
  filings made since the last published SEC insider data set, validated
  against the data set where both exist
- Shared one request pacer across all SEC sources so concurrent fetches stay
  within the SEC's rate limit
- Kept one research candidate per company across interlisted U.S. and
  Canadian listings, in the queue, frozen cohorts, and the backtest
- Added `--monthly --rehearsal`, which runs the whole cycle on a small sample
  with every output isolated under `data/rehearsal/`
- Fixed the monthly discovery step rejecting a clean run, found by the first
  rehearsal
- Turned the dashboard's research queue into a research screen: every queued
  name carries its v3 quintile and one screen status (passes, low v3
  quintile, rejected by filters, not scored by v3, illiquid, duplicate
  listing), the view defaults to names that pass, shows the backtest's
  quintile outcomes beside the list, and sorts by v3 order, insider
  purchases, dollar volume, or name
- Added `--screen-research` to test which signals rank names inside the v3
  screen, with a two-window rule fixed in advance, a year-by-year agreement
  count, and an out-of-sample tie-breaker test
- Started a forward test of a defensive ordering inside the screen
  (`defensive-v1`): names that pass carry a frozen defensive score in each
  research cohort, and resolutions compare it with v3's order on the same
  names, with the judging rule fixed in DECISIONS.md before any cohort
- Valued multi-class companies, which report period-end shares per class
  only, on their weighted-average basic shares (SEC extract `sec-facts-3`,
  recorded as `pit_shares_basis`); 95 more Oct 19 names are now scored by v3
- Fetched SEC extracts in parallel before `--refresh-fundamentals`, and let
  rescores read the provider statements their run collected however old, so
  an expired cache no longer clears a name's fundamentals
- Requested SEC company facts compressed
- Judged Form 4 listing freshness by the source's own clock, not the file's
  modified time
- Added `--unscored-research` to compare the names v3 never scores with the
  screen by group (financials, no fundamentals, other) on medians and win
  rates, and to scan signals inside the never-scored group
- Labelled closed-end funds and business development companies as
  `investment_fund` from EDGAR's filing record (a fund report within 400
  days, or a BDC election never withdrawn) and listed them after candidates
- Added a bank lane to the screen: tradeable banks in the cheaper half by
  earnings yield pass as `passes_bank_lane`, frozen into cohorts and reported
  against the dearer half and the v3 lane, with the judging rule fixed in
  DECISIONS.md
- Opened the dashboard on names passing either lane, with chips and filters
  for each lane and for funds
- Dropped price bars without a close wherever histories are read; on Oct 19
  102 tickers had an incomplete same-day bar that blanked every price signal
- Let rescores read their run's cached prices however old, restoring split
  adjustments every rescore after Oct 20 had lost, and rebuild price signals
  for rows whose last close was missing
- Gave annual-only filers a 550-day freshness limit and preferred a current
  annual figure over a stale quarterly window
- Kept SEC money facts in every reporting currency (`sec-facts-4`), converted
  live at 29 currencies' rates with cross rates, and skipped backtest
  valuation ratios when reporting and listing currencies differ
- Added `--ai-review-prepare RUN_ID [--top N]`, the first step of the AI
  review (AI_REVIEW_BRIEF.md): for the top names passing the v3 screen it
  writes a packet with the data-check figures from the run row and the
  screen fields from the queue row, and saves the latest annual report, the
  latest 10-Q and the current reports since the latest periodic report as
  plain text, each with its SHA-256, all accepted on or before the run's
  completion time. 20-F and 40-F filers get 6-Ks in place of 8-Ks. Names
  without an SEC registrant are recorded as `not_reviewed` by code
- Added a peer table (`peers.json`) to each prepared name: up to eight
  closest peers from the same run by SIC code and market cap, and the five
  largest SEC filers with the code on the anchor date, shortlisted by SEC
  public float and measured with the `fundamentals_pit` functions v3 uses.
  The code widens to three digits when fewer than three peers share it;
  peers that cannot be used are listed with the reason. SIC codes for every
  SEC filer with a ticker are indexed once from per-company submissions
  through the shared SEC pacer, then topped up
- Added the `ai-review` project skill (`.claude/skills/ai-review/`) and an
  `ai-reviewer` subagent limited to reading, searching and writing files:
  one subagent per company works through the fixed checklist `review-v1`
  and writes `review.json`, in batches that skip names already reviewed
- Added `--ai-review-check RUN_ID` and `--ai-review-freeze RUN_ID
  [--dry-run]`: every review is checked against the schema, every quote
  must appear word for word in the saved filing whose hash it cites, every
  cited peer metric must exist in `peers.json`, and every saved filing must
  still match its hash. Freezing writes `ai_reviews_RUN_ID.json` once, with
  the model, skill and checklist versions and each name's `peers.json` hash,
  keeps failed reviews as failed, and records the artifact in the run
  manifest. A dry run writes `ai_review_dry_run_RUN_ID.json`, outside the
  forward test
- Extended `--resolve-baselines` for research cohorts with an
  `ai_review_comparison`: frozen reviews joined to the cohort by ticker,
  outcomes by verdict per resolved horizon, the tested spread (`clear`
  minus `caution` and `avoid` together), and, reported only, `avoid`
  against the rest, the spread inside defensive thirds, and unexplained
  against explained discounts. The baseline file is never modified
- Fixed three fundamentals extraction bugs the AI review found: proxy
  pay-versus-performance figures no longer override the statements (INGN's
  net income had the wrong sign), trailing revenue is rescaled onto one basis
  after a restatement (CNDT), and the weighted-average share count replaces a
  period-end count it exceeds by more than 20%, not 100% (GTEC's Class B)
- Added a reader for filings SEC company facts skipped
  (`src/data_sources/sec_filing_facts.py`): from 2026 the API has dropped the
  statements of a fifth of 20-Fs, most XBRL 6-Ks and some 10-Qs, so those
  filings' own XBRL instances are read and merged into the extract
  (`sec-facts-6`). SANG's FY2026 40-F and GLBS's half-year 6-K are now read
- Added half-year trailing figures for filers that report twice a year, and
  ignored a weighted-average share count more than ten times the period-end
  count as a scale error (GLBS's 20-F tags it 1,000 times too large)
- Recorded that v3 gets no pending-deal filter: survivorship makes it
  untestable in the backtest, deal-specific SEC forms flag about 4% of the
  screen with mixed accuracy, and the AI review caught all three Oct 19 deals
- Added two-year free cash flow signals (`pit_free_cash_flow_prior_ttm`,
  `pit_fcf_yield_2y`, `pit_fcf_yield_low`, `pit_fcf_margin_2y`,
  `pit_fcf_margin_low`) and a `replaces` option for `--test-v3-change`; both
  pre-registered variants were rejected (better before 2022, slightly worse
  after), so v3 keeps one-year FCF
- Made `avoid` against the rest (`clear` and `caution` together) the AI
  review's primary forward-test measure, with `clear` against flagged names
  reported only, after the Oct 19 dry run gave no `clear` verdicts; changed
  before any real cohort, with checklist `review-v1` unchanged
- Added `--ai-review-report RUN_ID`, a readable HTML page and Markdown copy
  built by code from the frozen reviews: verdict counts, the data checks to
  trace, one card per company in queue order (reason, quoted findings
  linked to EDGAR, data check, peer medians, bear case, open questions),
  outcomes by verdict once horizons resolve, and audit details. Peer tables
  are shown only when they match the hash frozen with the review
- Showed each reviewed name's verdict in the dashboard's research screen,
  linked to its card in the report (`/ai-review/RUN_ID`); the screen's
  order and filters are unchanged
- Added market context (`src/market_context.py`, `market-context-v1`): index
  trend and drawdown for SPY, IWM and XIU.TO, the VIX, Treasury yields and the
  curve, high-yield bonds against Treasuries, sector returns, and breadth in
  the run's own tradeable names. All of it is read from the existing price
  source as of the last closed session at a run's anchor
- Added fixed `market-regime-v1` labels (uptrend, downtrend, correction and
  bear per index; VIX low, normal or high; size leadership), pre-registered
  before any cohort was read against them
- Froze a market summary into every new research cohort (`market_context`,
  outside the baseline ID) and carried it into resolutions
  (`market_context_at_freeze`) and the monthly report; a missing series never
  blocks a freeze
- Added `--market-context RUN_ID` and a Market panel on the dashboard
  (`/api/market`)
- Added `--regime-study RUN_ID` (`src/regime_study.py`), which groups a
  backtest's monthly ICs by the regime at each month-end and by what the
  market did next. v3's edge holds in every starting state but roughly
  doubles when the market falls next, so forward results are read against
  the market path
- Added `--size-band mid|large` to the backtest, which replays names filtered
  today for being too big in their own market-cap band and scores v3 within
  it, and `--size-study RUN_ID` (`src/size_study.py`), which applies the
  mid/large-cap rules fixed in advance. Neither band passed: no mid or
  large-cap screen
- Added a `deal_filings` hint to AI review packets (`deal-hint-1`,
  `ai-review-prepare-2`): filing types over the year to the anchor label a
  possible agreed deal, the company's own buyback tender, or a merger
  registration only. `--ai-review-prepare` lists the flagged names. The
  checklist and scores are unchanged
- Rescoring now cuts cached prices off at the run's date, so a refreshed
  cache cannot leak later bars or later splits into an old run (23 names had
  split since the Sept 18 run). The Sept 18 run was rescored on the corrected
  data; its frozen cohorts are untouched
- Deleted 21,695 superseded SEC extract cache files (versions 1 to 5,
  4.1 GB); only `sec-facts-6` is read
- Added `--scorecard` (`src/scorecard.py`): one report for every forward
  test. It counts the cohorts each pre-registered rule allows, pools them
  (mean, Newey-West t, positive cohorts) at every horizon, and checks the
  defensive, bank-lane, AI-review and large-cap criteria at 6M, marked
  provisional until 12 cohorts resolve. Moonshot is reported only. The
  monthly resolve step refreshes it
- Added two dashboard sections. **Large caps** (`/api/large-caps`) shows a
  run's frozen top 25 with its inputs (flagging names ranked on fewer than
  four), v3's view and, once resolved, each name's return against SPY.
  **Forward tests** (`/api/forward-tests`) shows the scorecard with each
  test's criteria and pooled readings. The monthly resolve step now
  refreshes the scorecard every cycle, so a new cohort is listed at once;
  the scorecard also lists each test's counted cohorts
- Fixed 1Y resolution. The resolver read only the one-year price cache,
  which is refetched every month, so by the time a 1Y horizon matured the
  series no longer reached the cohort's date and every name would have come
  back unresolved. Each horizon now uses whichever single series (one-year,
  else two-year) spans its window, and refreshes for cohorts older than 350
  days fetch two years. No result measured so far changes
- Fixed a forward rule for Score v3 (DECISIONS.md, 2026-11-05) and added it
  to the scorecard: v3.2 is kept as the screen only if its 6M rank
  correlation is positive with t of at least 2 and passing names beat
  rejected ones in at least 7 of 12 cohorts; v3.0 replaces it only if it wins
  on the same names with t of at least 2. Results are also split by whether
  SPY rose or fell, for reading only
- Added a large-cap forward test. `--freeze-large-caps RUN_ID`
  (`src/large_cap_cohort.py`) scores a run's companies above $10B on its last
  session with the backtest's code (new `as_of` setting) and freezes a
  `large_cap` baseline ranked by `improvement-v1`, with v3 beside it and a
  top-25 report. The monthly cycle runs it as a `large_caps` step, and the
  resolver measures it (`--baseline large_cap`). A cycle saved before the step
  existed runs it on the next attempt
- Taught the resolver about baseline kinds, reading each baseline's own
  cohort split so Moonshot and research cohorts stay separate; added
  `--baseline moonshot|research|all`
- Added `--resolve-baselines` to measure a frozen Moonshot forward
  baseline against realized prices: every eligible horizon per candidate,
  benchmark-relative, with selected-versus-control cohort reports
- Took both prices for a return from one provider series so a split
  cannot inflate it, and reported candidates whose prices stop before a
  horizon as unresolved rather than dropping them, since a vanished
  price is usually a delisting
- Gave a ticker return without a usable benchmark its own status instead
  of counting it as a failure, and added `--collect-prices` to refresh
  only the series that fall short of a horizon
- Left the frozen baseline file untouched; resolutions are separate
  artifacts recorded in the run manifest
- Added a Research Queue workspace to the dashboard: evidence-ranked table
  with basis chips, v3/v2/official scores, key ratios, exclusion markers,
  and filters by basis, country, sector, and search, read from the
  exported queue for the selected run
- Added an Evidence workspace showing the run's backtest: rank
  correlations per signal and horizon, outcomes by score quintile, top-N
  baskets, exclusion-filter diagnostics, and limitations
- Added Score v3, Fundamentals, and Insiders tabs to the candidate
  terminal with a model-rank strip (queue, v3, v2, official), per-signal
  percentile bars and explanations, point-in-time statement values with
  currency and quality labels, and Form 4 activity with its data-through date
- Added Canadian fundamentals: verified interlisted names resolve to their
  SEC registrant (root symbol plus a registrant-name check, so `ACT.TO` no
  longer maps to Enact Holdings) and use filed IFRS or US-GAAP facts;
  everyone else falls back to provider quarterly and annual statements with
  conservative estimated filing dates, labeled `estimated_filing_dates`
- Added IFRS taxonomy aliases, multi-currency SEC units with a dominant
  reporting currency per filer, annual-figure fallback for TTM values when
  quarterly data is absent, and `pit_reporting_currency` / `pit_data_quality`
  on every row
- Converted trading-currency prices and market caps into the reporting
  currency using cached CADUSD rates before computing valuation ratios;
  when no rate is known the ratios are skipped and the status says so
- Added `get_financial_statements` to the provider stack with weekly caching
- Bumped the SEC extract version to `sec-facts-2`; cached extracts refresh
  once on their next use (about 2,100 requests over a full run)
- Added sector applicability to shadow models: signals listed under a
  model's `sector_exclusions` neither score, rank, nor filter companies in
  that sector and count as unavailable for the confidence gate; Score v3
  now treats sales yield, net cash, free-cash-flow yield and margin, and
  operating margin as not applicable to Financial Services, so banks fall
  back to Score v2 instead of being ranked on inapplicable measures
- Added `--rescore-run` to reapply the current shadow models to a completed
  run from cached data only: fills missing SEC fundamentals and refreshes
  Form 4 signals as of the run's completion date, rewrites checkpoints and
  reports, and re-exports the research queue with no provider calls
- Added a compact, cached source for the SEC's quarterly insider-transaction
  data sets (Forms 3/4/5), keeping open-market purchases and sales with
  filing dates, values, and reporting-owner relationships
- Added point-in-time Form 4 signals (purchase and sale counts, distinct
  buyers, officer purchases, net value and its ratio to market cap, cluster
  buying, days since last purchase) with a data-through date
- Added `--with-insiders` to `--backtest-run` and live-run insider lookup
  for U.S. filers, with an `insiders_status` field on each row
- Accepted `ins_*` signals in the shadow-model registry and exclusions
- Weighted net insider purchases (10 points) in Score v3 in place of medium
  momentum after the full-universe backtest showed a one-year IC of 0.07
  positive in 91% of months; v3's one-year IC rose from 0.10 to 0.11 and its
  top-quintile median, trimmed mean, and win-rate spreads all widened
- Added a research queue ordered by validated evidence: Score v3 first,
  Score v2 for companies without fundamentals, then the official Discovery
  Score; exported as `research_queue_*.csv/json` with basis, tier, drivers,
  exclusion reasons, and the preserved official rank
- Switched `--research-run` packets to the research queue by default, with
  `research_ranking.packet_source` able to restore the calibration scenario
- Generalized the cross-sectional scorer into a signal registry that accepts
  both price signals and point-in-time `pit_*` fundamentals, with
  percentile-based exclusion filters and a minimum-confidence gate
- Added shadow Score v3, an evidence-weighted value and quality composite
  (sales yield, net cash, free-cash-flow yield and margin, operating margin,
  low dilution, plus a price tilt) that excludes bottom-quintile margins,
  top-quintile dilution, and top-quintile revenue growth
- Collected SEC company facts for U.S. filers during live runs when
  `SEC_USER_AGENT` is set, with per-company failure isolation and a
  `fundamentals_status` field; `pit_*` signals and `latest_close` now appear
  on successful rows
- Added excluded-versus-retained filter diagnostics to the backtest
- Preferred the highest-priority taxonomy tag per reported period and kept
  trailing-twelve-month windows within one tag, so component revenue lines
  can no longer replace consolidated totals
- Named limited backtest artifacts with a `_limitN` suffix so samples never
  overwrite full-universe results for the same source run
- Loaded an untracked `.env` file at startup so `SEC_USER_AGENT` can stay
  out of shell history and configuration files; added `.env.example`
- Fixed the end-of-run summary crashing on undefined provider statistics
  after every completed run
- Converted `requirements.txt` from UTF-16 to UTF-8 so pip can read it
- Added an idempotent offline SQLite index for completed manifests and results
- Added exclusive `--index-run` and `--history-summary` commands
- Kept existing run files authoritative while establishing a queryable history layer
- Added offline two-run comparison with presence, status, rank, score,
  confidence, and data-quality change classification
- Added deterministic JSON and CSV history-comparison reports
- Added status-transition matrices and country/sector composition deltas
- Added offline per-ticker timelines across indexed run history
- Added automatic weekly Markdown briefings from the latest comparable runs
- Added compatibility warnings for strategy/configuration fingerprint changes
- Added a loopback-only, dependency-free historical intelligence dashboard
- Added enforced read-only SQLite connections for all history query surfaces
- Added interactive candidate filters, ticker timelines, and weekly movers
- Added within-run score percentiles and plain-language standing descriptors
- Added score and confidence definitions that distinguish signals from forecasts
- Added technical and fundamental factor explanations to candidate details
- Added compressed run-linked price and benchmark snapshots with provenance gates
- Added offline period-return and benchmark-relative performance calculations
- Added interactive 1M/3M/6M/1Y candidate price charts
- Changed the local dashboard to a responsive dark visual theme
- Redesigned price charts with actual-price and benchmark-comparison modes,
  date axes, range controls, and hover values
- Added possible corporate-action detection and suppression of contaminated returns
- Added plain-language SPY and XIU.TO benchmark definitions
- Added split and dividend collection to future Yahoo price histories
- Added verified split adjustment without double-adjusting normalized prices
- Added chart quality classifications, split markers, volume bars, and coverage
- Added read-only side-by-side comparison for two to five indexed candidates
- Added multi-ticker normalized performance charts and factor-strength heatmaps
- Added persistent named dashboard watchlists isolated from indexed history
- Added tracked status, rank, and score changes versus the prior indexed run
- Redesigned the dashboard as a responsive fintech research terminal
- Added plain-language Score Story summaries with rank, median, driver,
  constraint, coverage, and missing-data context
- Added YTD performance, price summaries, 20/50/200-session moving averages,
  chart zoom, crosshairs, and corporate-action annotations
- Preserved adjusted daily OHLCV in compressed run-linked price snapshots
- Added candlestick charts, color-coded volume, full OHLCV hover values, and
  linear/logarithmic price axes
- Added EMA 20 and Bollinger Band overlays alongside SMA 20/50/200
- Added explicit OHLCV coverage and close-only legacy chart fallback
- Fixed Canadian universe refreshes for changing TMX dated metric headers
- Derived Canadian source dates from each TMX workbook instead of hardcoding May
- Added an offline Moonshot Discovery lane for $2M–$50M operating equities
- Added separate Upside Potential, Risk of Ruin, confidence, and missing-data
  analytics without changing official scores or ranks
- Added deterministic Moonshot CSV/JSON exports and manifest provenance
- Added nano-cap/micro-cap cohorts and explicit pending liquidity, drawdown,
  dilution, and reverse-split requirements
- Added Moonshot average-dollar-volume, realized-volatility, maximum-drawdown,
  share-dilution, and reverse-split risk factors
- Added run-compatible offline price-cache reuse and reusable market-evidence
  artifacts with per-company provenance and failure isolation
- Added explicit bounded `--collect-market-risk` collection with cached Yahoo
  price/share history and existing provider safety controls
- Blocked Moonshot watch and priority labels until market-risk coverage is
  sufficient, with unresolved risk bands for incomplete evidence
- Treated zero trading volume as valid maximum liquidity risk instead of a
  missing value
- Added a configurable 99% synchronized-cohort gate with explicit residual
  exclusions for Moonshot calibration
- Added offline Moonshot calibration across baseline, growth, survival, and
  trading-viability weighting scenarios
- Added top-list overlap, rank-sensitivity, factor-distribution, outlier, and
  country/size/sector cohort analytics
- Added hard data-integrity gates and configurable cohort-dispersion review
  gates without imposing country or size quotas
- Added candidate-level upside-driver, risk-driver, warning, and sensitivity
  validation exports
- Added immutable all-cohort forward-test baselines with fixed 1M, 3M, 6M,
  and 1Y eligibility dates
- Added a read-only Moonshot Research Terminal to the local dashboard
- Added Moonshot classification, country, size-tier, and text filters with
  distinct upside, risk-of-ruin, evidence, and market-risk displays
- Added candidate factor anatomy, risk warnings, stress-scenario ranks, and
  immutable forward-horizon status views
- Added dashboard calibration gates, scenario overlap, and country, size-tier,
  and sector selection-rate diagnostics without provider or AI calls
- Added `--rescore-into NEW_RUN_ID` to `--rescore-run`, which rescores a copy
  of a run and leaves the original and everything frozen from it untouched
- Large-cap cohort names now get a year of price snapshots from the cohort's
  two-year cache, at freeze and on `--index-run`, so the dashboard draws their
  price lines
- Added the dashboard's AI review tab: verdict counts, one line per reviewed
  name in screen order, data-check disagreements grouped by figure, and a
  readable page per company. Reviews not frozen yet are shown, read only and
  labelled not frozen; the screen's verdict chips open the company's page
- Added the dashboard's Since frozen tab: the AI-reviewed top of the v3 screen
  and the large-cap top 25, measured daily from each name's freeze-date close
  against its benchmark, with SPY and IWM, an equal-weight line, the split by
  AI verdict, auto-refresh from Yahoo's free daily data while the tab is open,
  and a TradingView watchlist export
- Added a chart view to the Since frozen tab: candles, volume and 50/200-day
  averages from 5 days of 5-minute bars to 5 years of weekly bars, the freeze
  date and freeze-date close marked, the benchmark rebased to the freeze, the
  AI verdict and screen numbers beside it, and arrow-key stepping through the
  tracked names; drawn with TradingView's Lightweight Charts, vendored

## v0.3.0 Intelligence — 2026-08-09

- Started Sprint 5 batch release validation
- Added Responses API token-usage reporting for uncached research synthesis
- Added candidate-level automated audit and finalized release CSV artifacts
- Added explicit approved, rejected, incomplete, and not-ready batch outcomes
- Added deterministic claim-risk triage and configurable review sampling
- Added mandatory high-risk and per-section review coverage with stable claim IDs
- Added tamper detection between audited samples and finalized review queues
- Added country-balanced ranked research selection
- Added curated, allowlisted Canadian issuer-primary evidence collection
- Added country-aware SEC/Canadian provider routing and provider provenance
- Fixed synthesis cache misses caused only by volatile evidence retrieval times

- Added the v0.3 specification and staged acceptance criteria
- Added configuration-driven structural asset classification
- Exclude obvious acquisition vehicles, shell companies, and non-equities
- Added explainable factor results, score confidence, and JSON breakdowns
- Preserved v0.2 numerical scoring during the framework transition
- Added versioned metadata caching for expanded provider fields
- Added shadow growth, profitability, cash-flow, and balance-sheet factors
- Added fundamental score, normalized score, confidence, and JSON breakdown
- Added curated top-candidate reports with separate fundamental ranking
- Added factor coverage, confidence, exclusion, country, and sector analytics
- Added deterministic interleaved Canadian/U.S. validation sampling
- Added shadow earnings-yield, sales-yield, and EV/EBITDA valuation factors
- Added shadow liquidity, leverage, and earnings-quality risk factors
- Added formal fresh, undated, missing, invalid, and stale data policies
- Added quality-adjusted fundamental confidence and report provenance
- Added officially ordered calibration CSV and aggregate analysis JSON
- Added country, sector, technical, and fundamental candidate percentiles
- Added rank correlation, top-list overlap, disagreement, and outlier analysis
- Added configurable 100/0, 80/20, and 70/30 experimental blend scenarios
- Added configurable cap/invalid policies for extreme fundamental inputs
- Added sector applicability exclusions without artificial confidence loss
- Added confidence-adjusted blends with minimum-confidence eligibility
- Added sector-relative fundamental percentiles and ineligibility explanations
- Added top-20/50/100 overlap, scenario movement, and factor-readiness analysis
- Added dynamically selected cross-market core fundamental factors
- Added country and sufficiently sized country/sector peer percentiles
- Added continuous confidence scaling toward a neutral fundamental percentile
- Constrained fundamental reranking to a top-100 pool and 25-company bands
- Added country-fairness, retention, and movement acceptance gates
- Added automatic experimental-scenario pass/fail recommendations
- Added offline recalibration from complete atomic run checkpoints
- Added decision-ready reports for every passing weighted scenario
- Added rank-movement, core-factor, peer, and data-treatment explanations
- Added combined top-25 scenario review and composition summary artifacts
- Added recalibration provenance to saved run manifests
- Added side-by-side passing-scenario comparison and consensus ranking
- Added rank sensitivity and top-10/25/50/100 agreement measurements
- Added conservative automatic scenario recommendation with gate validation
- Selected the passing 80/20 model as the configured v0.3 research scenario
- Added the final selected v0.3 research-candidate queue and decision record
- Added offline top-N research-packet generation from the selected v0.3 queue
- Added deterministic technical, fundamental, peer, quality, and question data
- Added a pluggable research-provider interface and versioned safe prompt
- Added persistent synthesis caching and per-company provider failure isolation
- Added JSON and Markdown research artifacts with manifest provenance
- Kept AI synthesis disabled by default and unable to change scores or ranks
- Added opt-in, cached primary SEC filing collection for research candidates
- Added curated source manifests with HTTPS allowlists and source priorities
- Added evidence freshness, SHA-256 hashes, deduplication, and failure isolation
- Added citation validation against attached evidence and explicit claim classes
- Added evidence provenance to research packets and saved run manifests
- Added evidence cache hit, miss, expiry, and read-error run statistics
- Added opt-in OpenAI Responses API research synthesis with strict JSON schema
- Added bounded filing excerpts and prompt-injection-resistant source handling
- Required evidence-bound citations for every sourced synthesis claim
- Added interpretation labels and rejection of ranking or recommendation fields
- Added model-aware synthesis caching, failure isolation, and no-evidence skips
- Added validated claim/citation metrics and readable research brief exports
- Added offline saved-research audits with configurable acceptance gates
- Added country evidence, synthesis, citation, section, error, and integrity metrics
- Added claim-level human-review queues with explicit accuracy/support decisions
- Added guarded research-review finalization and manifest acceptance provenance
- Increased synthesis output headroom and constrained briefs for concise completion
- Added explicit diagnostics for Responses API incomplete-output conditions
- Required evidence citations for interpretations as well as sourced facts
- Changed citation coverage to measure all research claims

## v0.2.0 Performance — 2026-07-25

Validated against the complete 6,424-company North American universe:

- 3,158 companies scored successfully
- 2,964 companies removed by explainable pre-filters
- 302 companies rejected for insufficient price history
- Zero provider or pipeline errors

- Added a configuration-driven market-cap pre-filter
- Skip price-history downloads for companies rejected by the pre-filter
- Report filtered companies separately from provider errors
- Corrected nested output-directory configuration loading
- Added persistent metadata and price-history caching with configurable TTLs
- Added per-run cache statistics and recovery from unreadable cache entries
- Added bounded concurrent metadata and price-history collection
- Added deterministic result ordering, benchmark reuse, and failure isolation
- Added configurable transient-provider retries with exponential backoff
- Added retry and exhausted-attempt statistics to run summaries
- Added resumable runs with configuration and universe fingerprints
- Added atomic per-company checkpoints and structured run manifests
- Added reproducible `--tickers` and `--limit` smoke-run options
- Added shared provider pacing and global Yahoo rate-limit cooldowns
- Added separate metadata and price-history worker limits
- Made completed runs with provider errors resumable
- Added a provider circuit breaker for persistent rate limiting
- Split scoring failures from provider errors in run summaries
- Completed the v0.2 Performance milestone

## v0.1 Foundation

- Project architecture established
- JSON configuration
- US universe builder
- Canadian universe builder
- Dynamic universe loading
- Documentation v1
