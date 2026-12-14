# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-15

First public release: the x402 payer judgment engine from x402-traffic-classifier as a standalone
library and CLI.

### Added
- Seven signal functions: `detect_common_funder`, `detect_circular_flow`,
  `detect_cadence_regularity`, `detect_identical_amounts`, `detect_payer_concentration`,
  `detect_wallet_age`, `detect_funder_confound`.
- `score_settlements` and `score_settlements_with_funding`: estimated organic share, class counts,
  fired signals and confound annotations. `CombinedScore.to_aggregate_dict()` returns counts and
  shares with no wallet addresses.
- `x402-signals score` (JSONL, JSON or CSV; `--funding`, `--aggregate`) and `x402-signals fetch`.
- Funding lookup over public JSON-RPC, no API key: each payer's first funding transfer (ETH or USDC)
  and first active block by bisecting archive state, USDC funders in the window, seller in/out
  links, and the classifier's high-fan-out funder filter (nonce >= 50,000, > 500 recipients,
  > 20 unrelated funded payers). As in the classifier, only payers in the current sample count as
  unrelated (`unrelated_funded_payers`); wallets outside the sample are unknown. Cached, rate
  limited, bounded by `--lookback-days`.
- Bundled x402 facilitator registry and shared-payTo registry from the classifier. `fetch` keeps
  only EIP-3009 transfers whose authorizer is the payer and whose transaction was submitted by a
  registered facilitator, and never drops or misfiles a settlement when a receipt lookup fails.
- The funder confound is an annotation only: classes and common-funder results are identical with
  `annotate_confounds=False`, and tagged exchanges/bridges are not removed from operator-test
  matching.
- Tests on a simulated chain with 2 s and 200 ms blocks (mocked RPC), CI on Python 3.10-3.12.
- A one-day Base mainnet example: raw settlements, raw funding facts and an aggregate-only summary.
