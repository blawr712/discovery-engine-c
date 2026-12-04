# Vendored libraries

The dashboard runs offline from this folder; nothing is loaded from a CDN.

## TradingView Lightweight Charts 5.2.1

- File: `lightweight-charts.standalone.production.js`, unmodified, from the npm
  package `lightweight-charts@5.2.1`
  (`https://registry.npmjs.org/lightweight-charts/-/lightweight-charts-5.2.1.tgz`).
- Package integrity (npm `dist.integrity`):
  `sha512-IVwoK1RLFiLPubaKIjNbtjWLnpPMqiABSrTay6whmNa8L1+19292VtHJ+BWyPUuLCwF0tcQlhEWd1CLB2a1nsQ==`
- Licence: Apache License 2.0, copied in `lightweight-charts.LICENSE.txt`.
  Copyright (c) 2026 TradingView, Inc. TradingView Lightweight Charts™.
- Attribution: the licence asks for a link to https://www.tradingview.com/ on
  the page. The chart view keeps the library's attribution logo switched on,
  which the library documents as meeting that requirement.

Used by the Since frozen tab's chart view (`#chart/RUN_ID/TICKER`). The
server serves it at `/assets/vendor/lightweight-charts.js`.
