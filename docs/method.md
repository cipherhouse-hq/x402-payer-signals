# Method

`x402-payer-signals` scores public Base mainnet USDC x402 settlements with fixed, readable rules.
Every output is an estimate of behaviour seen onchain. It is not proof of who controls a wallet,
of wash trading, or of intent.

The rules and thresholds are copied from the x402-traffic-classifier engine this package was
extracted from. Where this package differs, the difference is called out below.

## 1. Input

A settlement is one USDC `Transfer` from a payer to a seller's `payTo` address in a transaction that
also emits USDC `AuthorizationUsed` for that payer (EIP-3009). `fetch` keeps a settlement only when
the transaction was submitted (`tx.from`) or routed (`tx.to`) by an address in the bundled x402
facilitator registry (`src/x402_payer_signals/data/facilitators.json`, taken from the open-source
Merit-Systems/x402scan registry). `--any-submitter` turns that check off.

Timestamps always come from block headers (`blockTimestamp` on the log, or
`eth_getBlockByNumber`). Nothing assumes a fixed block time. Base moved from 2 s to 200 ms blocks on
2026-11-05, so a block-count estimate of time would be off by 10x across that date.

## 2. Signals

| Signal | Rule | Denominator / scope |
|---|---|---|
| Common funder | A non-excluded address funded >= 2 sampled payers. Operator-test trace: payer funded by the `payTo` it pays, or by an address that also funded that `payTo`, or (single-seller payers) by a first-hop address the `payTo` funded. | Per funder; excluded: zero address, USDC, facilitators and high-fan-out funders (section 4). |
| Circular flow | Directed cycle of length 2 or 3 (`A -> B -> A`, `A -> B -> C -> A`) over settlement edges plus funding edges. | Whole sample. |
| Cadence regularity | `gap_cv` = population std / mean of a payer's inter-payment gaps. Mechanical: `gap_cv <= 0.45` with >= 8 payments. Near-constant: `gap_cv < 0.01` with >= 8 payments. | Per payer. |
| Identical amounts | `uniformity = 1 - (unique amounts rounded to 4 dp - 1) / (payments - 1)`; fires at `uniformity >= 0.85` with >= 4 payments. | Per payer. |
| Payer concentration | Settlements by the top 1 / 3 / 10 payers divided by all settlements in the sample. Fires when top-1 >= 50% or (more than 3 payers and) top-3 >= 80%. | All settlements (same denominator as the classifier's `top_payer_share`). |
| Wallet age | Days from the wallet's first active block to its first settlement in the sample. Young: < 7 days. | Payers whose first activity falls inside the lookback. |
| Funder confound | A payer's funder funded >= 2 sampled payers and is a facilitator, a tagged exchange or bridge, or a high-fan-out address. | Annotation only. |

### Payer classes

Payers with >= 3 settlements are scored as `operator_test`, `human`, `agent` or `script` by the
classifier's additive rules: operator-test trace first, then wallet bytecode (`eth_getCode`),
non-x402 nonce (`eth_getTransactionCount`; facilitators pay gas for EIP-3009, so x402 payments do not
raise it), cadence, amount uniformity and ticket size, number of distinct `payTo` addresses (not
penalised when more than half the spend goes to a known shared multi-agent `payTo`), hour-of-day
spread scaled to the hours the window covers, and dependent-call bursts. Payers with 1-2
settlements are `insufficient_data` and left out of every share.

`estimated_organic_share = (human + agent) / (operator_test + human + agent + script)`.

The confound annotation never changes a class or a common-funder result: `score_settlements`
gives identical classes with `annotate_confounds=False`, and a test checks that. Operator-test
matching and common-funder clusters use the classifier's baseline exclusion (zero address, USDC,
facilitators, high-nonce and high-fan-out funders). Tagged exchanges and bridges are not excluded
from that baseline; an exchange hot wallet normally falls to the nonce rule anyway. (The classifier
briefly excluded tagged funders from operator-test matching too, which changed classes; this
package does not.)

## 3. Funding lookup (`fetch`)

`fetch` finds funders and wallet ages with public JSON-RPC only. No explorer and no API key.

1. **First activity.** For each payer, bisect archive state between the lookback start
   (default 730 days) and its first settlement block. A block counts as active when the wallet has
   nonce > 0, ETH balance > 0 or USDC balance > 0. About 27 rounds of batched `eth_getTransactionCount`,
   `eth_getBalance` and `balanceOf` calls. A wallet already active at the lookback start is reported
   as "older than lookback".
2. **First funding transfer.** In the first active block, the earliest ETH transaction or USDC
   `Transfer` into the wallet gives the first funder. A USDC mint (Transfer from the zero address,
   e.g. a CCTP bridge-in) is recorded as a bridge funder.
3. **Window funders.** Senders of USDC to each payer during the fetch window, as in the classifier.
4. **Seller links.** USDC the seller sent out during the window, and non-x402 USDC the seller received.
5. **Fan-out facts** for every candidate funder: current nonce, distinct USDC recipients in the
   window, and funded addresses not linked to the seller.

The default archive endpoint is `https://mainnet.base.org` (keyless, 25 calls/s counting batch
items; the client stays under that). Results are cached in `~/.cache/x402-payer-signals/`
because a wallet's first activity does not change. A 1-day, ~50-payer seller takes a few minutes
on a cold cache.

## 4. Exchanges, bridges, facilitators and custodial treasuries

Shared funding is ambiguous on a public ledger. Users of the same exchange, bridge, facilitator or
custodial agent-wallet treasury share a funder without any coordination, and on the funding graph
alone they look like a wash pool ([arXiv:2607.12575](https://arxiv.org/abs/2607.12575)).

A funder gets the confound annotation when it is:

- a registered x402 facilitator address, or a settlement submitter in the sample;
- tagged in `KNOWN_FUNDER_TAGS` (two exchange hot wallets and one bridge from public BaseScan tags,
  plus the zero address for USDC mints);
- high fan-out, using the classifier thresholds: nonce >= 50,000, more than 500 USDC recipients in
  the window, or more than 20 funded addresses unrelated to the seller. A funder whose outgoing logs
  are too large for the RPC to return counts as high fan-out.

"Unrelated funded addresses" follows the classifier's rule: only payers in the current sample
count, minus the payers of a seller the funder is linked to (it funded the seller, or the seller
funded it). Wallets outside the sample are unknown, not unrelated, so they never make a funder look
like a faucet. A single-seller `fetch` therefore rarely trips this rule; the nonce and
500-recipient rules still catch exchanges and routers.

## 5. Limits and false positives

- **Estimates, not proof.** These are behavioural rules over public data.
- **Fixed-price APIs** trigger identical amounts for loyal callers; a polling agent with a fixed
  schedule triggers mechanical cadence.
- **Shared `payTo` addresses** hide how many services a payer uses. Only one is bundled
  (`data/shared_payto.json`); pass `shared_payto_addresses` for others.
- **Wallet age** can read too young for a wallet that was emptied to zero and refilled before the
  lookback search (bisection finds a switch from empty to active, not always the first one), and is
  unknown for wallets older than the lookback.
- **ETH sent by a contract** (an internal transfer, e.g. some bridges and smart-wallet factories)
  leaves no log, so that first funder is "unknown".
- **Window-limited funders.** Funders are the first funder plus USDC senders during the fetch window,
  not a wallet's full history.
- **Failed calls never settle**, so retries and HTTP 402 errors are not seen.
- **The tag list is short.** Exchange and bridge wallets that are not tagged and stay under the
  fan-out thresholds can still form a common-funder cluster.

## 6. External cross-checks

- **Four Pillars, "x402 on Polygon: Is it GAMED?" (2026-02-10).**
  [research.4pillars.io](https://research.4pillars.io/en/research/x402-on-polygon-real-or-gamed).
  Uses Artemis's split of x402 transactions into "Real Tx" and "Gamed Tx" and reports that Gamed Tx
  averaged 63.94% of transactions from 2025-11-09 to 2026-02-07. It also describes 30 wallets that
  each made 3,771-3,860 transactions a day, with a 0.5% coefficient of variation across wallets and
  a 5.5% CV in the hourly distribution. That is a cross-wallet and hourly CV, not the per-payer
  inter-payment CV used here; it is cited only as a sense of how regular scripted traffic can be.
- **Visa and Artemis, "Agentic Payments from the Ground Up: What the Onchain Data Tells Us"
  (last updated 2026-07-14, data as of 2026-04-21).**
  [visa.com](https://www.visa.com/en-us/thought-leadership/innovation/agentic-payments-from-the-ground-up),
  [full report (PDF)](https://www.visa.com/vcom-assets/content/dam/visa/reimagine-visa/thought-leadership/documents/agentic-payments-report.pdf).
  A joint report on Artemis Analytics onchain data. It puts x402 at roughly $15.0 million in
  adjusted volume across 109.6 million transactions, where adjusted totals "exclude identified wash
  and test activity". Artemis's filter logic is not public. (Artemis's own agentic-payments
  dashboard announces that its crypto data is retiring on Dec 21, so it is not linked here.)
- **a16z crypto, Noah Levine, "The honest number behind AI agent payments".**
  [a16zfrontier.com](https://a16zfrontier.com/posts/article/ai-agent-payments-honest-number).
  "$24 million reported. $3 million onchain. $1.6 million after removing wash trades", using an
  Artemis wash-trading filter that flags wallets paying themselves or cycling funds.
