# x402-payer-signals 0.1.0

First public release. It packages the x402-traffic-classifier payer judgment engine as a Python
library and CLI, so anyone can check a Base seller's x402 traffic from public
data.

## What it does

- Fetches a seller's x402 settlements on Base mainnet (EIP-3009 transfers submitted by a registered
  facilitator), with timestamps from block headers. Base's switch to 200 ms blocks on 2026-11-05
  does not affect it.
- Looks up each payer's first funding transfer and wallet age, its USDC funders, and whether funders
  are exchanges, bridges, facilitators or high-fan-out routers. Public RPC only, no API key.
- Scores seven signals: common funder, circular flow, cadence regularity, identical amounts, payer
  concentration, wallet age and funder confound. Confounds are annotations and never change a
  payer's class.
- Reports an estimated organic share. It is an estimate from public behaviour, not proof of
  identity or intent.

## Example

One day of one Base seller (`examples/`):

```text
Estimated organic share: 25.0% of classified payers (6/24; 24 insufficient_data).
Settlements: 1134 | Payers: 48 (classified: 24, insufficient_data: 24)
Payer breakdown: human=0, agent=6, script=18, operator_test=0
Concentration (settlements): top1=19.8%, top3=50.0%, top10=81.5%
Cadence: 9 mechanical, 0 near-constant | Identical amounts: 11 payers | Circular flows: 0
Common funder: 2 shared-funder clusters (15 payers), 0 operator-test matches
Wallet age: 48 checked, 2 younger than 7 d, 0 older than lookback, median 56.3 d
Funder confounds (annotation only, never a verdict): 7 payers (custodial_or_router=7)
Signals fired: common_funder, cadence_regularity, identical_amounts, wallet_age, funder_confound_annotation
```

## Install

```bash
pip install git+https://github.com/cipherhouse-hq/x402-payer-signals.git@v0.1.0
```

## Verification

37 tests pass (including fetch, funding lookup and scoring end to end on a simulated chain with mocked RPC) on Python 3.10, 3.11 and 3.12 in CI.
