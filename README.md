# x402-payer-signals

Onchain signals for estimating how much x402 payment traffic on Base is organic and how much is
manufactured: cron loops, load tests, operator self-payments, wash loops.

Raw x402 settlement counts mix all of these together. This package reads public Base data and
scores each payer of a seller with seven signals and a transparent classifier. The output is an
estimate, not proof: see [Limits](#limits-and-false-positives).

A hosted report built on this engine is published on the CipherHouse site (daily updates are paused):
[x402.ratingplay.cc](https://x402.ratingplay.cc/?utm_source=github-readme&utm_medium=referral&utm_campaign=x402-payer-signals).
See a [sample seller report](https://x402.ratingplay.cc/report/sample/?utm_source=github-readme&utm_medium=referral&utm_campaign=x402-payer-signals) for what it shows.

## Install

Python 3.10 or newer. No third-party runtime dependencies.

```bash
pip install git+https://github.com/cipherhouse-hq/x402-payer-signals.git@v0.1.0
```

From a clone, with tests:

```bash
git clone https://github.com/cipherhouse-hq/x402-payer-signals.git
cd x402-payer-signals
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

## Quickstart

Score the bundled Base sample (run from the repository root):

```bash
x402-signals score examples/base_sample_settlements.jsonl --funding examples/base_sample_funding.json
```

Fetch a seller's last day of settlements from Base mainnet, look up funders and wallet ages, and
score them:

```bash
x402-signals fetch --seller 0xe9030014f5dae217d0a152f02a043567b16c1abf --days 1 \
  --out settlements.jsonl --funding-out funding.json --score
```

`fetch` needs no API key. It uses public RPC endpoints (`--rpc-url` or `X402_BASE_RPC_URL` to
override) and, for wallet age, the archive state served by `https://mainnet.base.org`
(`--archive-rpc-url` or `X402_BASE_ARCHIVE_RPC_URL`). A one-day window for a seller with about 50
payers takes a few minutes the first time; first-funding results are cached in
`~/.cache/x402-payer-signals/` and reruns are faster. `--no-funding` skips the funding lookup.

Output flags for both commands: `--json` (full result, includes addresses), `--aggregate` (counts and
shares only, no addresses: use this for anything you publish), `--output FILE`.

From Python:

```python
from x402_payer_signals import score_settlements

settlements = [
    {"tx_hash": "0x01", "block_number": 70000000, "timestamp": 1797100000,
     "payer": "0x1111111111111111111111111111111111111111",
     "pay_to": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "amount_usdc": 0.01},
    # ...
]
result = score_settlements(settlements)
print(result.summary)
print(result.to_aggregate_dict()["signals"])
```

`score_settlements_with_funding(settlements, funding_report)` adds the funder and wallet-age data
written by `fetch --funding-out`.

## Signals

| Signal | Fires when | Function |
|---|---|---|
| Common funder | An address funded 2+ sampled payers, or a payer traces to the seller (funded by the `payTo`, by the `payTo`'s funder, or via a first hop from it). Facilitators and high-fan-out funders are excluded, as in the classifier. | `detect_common_funder` |
| Circular flow | Funds go round a 2- or 3-address cycle, e.g. payer pays seller and seller funds payer. | `detect_circular_flow` |
| Cadence regularity | A payer with 8+ payments has inter-payment gap CV <= 0.45 (mechanical) or < 0.01 (near-constant). | `detect_cadence_regularity` |
| Identical amounts | A payer with 4+ payments repeats the same amount (uniformity >= 0.85). | `detect_identical_amounts` |
| Payer concentration | Top-1 payer >= 50% of settlements, or top-3 >= 80%. Denominator is all settlements. | `detect_payer_concentration` |
| Wallet age | The wallet's first activity was less than 7 days before its first payment in the sample. | `detect_wallet_age` |
| Funder confound | A shared funder is an exchange, bridge, facilitator or high-fan-out address. Annotation only: classes and common-funder results are identical with or without it. | `detect_funder_confound` |

Payers with 3+ settlements are classed `human`, `agent`, `script` or `operator_test`.
`estimated_organic_share` is (human + agent) / classified payers. Payers with 1-2 settlements are
`insufficient_data` and are left out of every share. Formulas, thresholds and the funding lookup are
in [docs/method.md](docs/method.md).

## Example: one Base seller, one day

`examples/` holds one day of public settlements to one Base seller
(`examples/base_sample_settlements.jsonl`: 1,134 settlements from 2026-12-13 07:24 to
2026-12-14 07:19 UTC, all submitted by Coinbase CDP facilitator addresses) and the funding facts
`fetch` found for its payers (`examples/base_sample_funding.json`). Neither file labels any
address. The aggregate result is in `examples/base_sample_summary.json`:

```text
$ x402-signals score examples/base_sample_settlements.jsonl --funding examples/base_sample_funding.json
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

How to read it: 24 of 48 payers made one or two payments and are not classified. Of the 24 that
were, 18 look scripted (mechanical cadence, one endpoint, the same small amount). One funder
address sent the first USDC to 13 of the 48 payers, in batches of one to four wallets a few
seconds apart, on five different days. It is not an exchange or router by the fan-out rules, so it
counts as a common funder. Another 7 payers were funded by exchange-scale or router-scale
addresses; those are annotated as confounds. Circular flow and payer concentration were computed
and did not fire.

## Limits and false positives

- **Estimates, not proof.** These are rules over public onchain behaviour. They say nothing about
  who controls a wallet or why it pays.
- **Exchanges and custodial treasuries.** Many unrelated users withdraw from the same exchange or
  agent-wallet treasury, so they share a funder. High-fan-out funders are excluded from
  common-funder evidence; a tagged exchange or bridge below those thresholds still counts, with a
  confound annotation next to it. Read clusters that carry a confound with that in mind.
- **Fixed-price APIs and schedules.** A real API with one price triggers identical amounts for
  loyal callers; an agent polling on a timer triggers mechanical cadence.
- **Shared receiving addresses.** Marketplaces that route many services through one `payTo` make
  payers look single-endpoint. One such address is bundled; pass more with
  `shared_payto_addresses`.
- **Wallet age.** Unknown for wallets older than the lookback (730 days by default); can read too
  young for a wallet that was emptied and refilled.
- **Funders are partial.** First funder plus USDC received during the window. ETH sent by a contract
  leaves no log and shows as an unknown funder.
- **Failed calls are invisible.** Only settled transfers are onchain; HTTP 402 retries are not.

## License

Apache-2.0. See [LICENSE](LICENSE).
