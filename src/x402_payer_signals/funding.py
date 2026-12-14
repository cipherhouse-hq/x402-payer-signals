"""Onchain USDC funder-link and confound resolution for x402 payer analysis."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from .log_parser import USDC_BASE

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# Exclude CEX hot wallets / public routers / high-fan-out faucets from operator-test matches.
HIGH_NONCE_FUNDER_CUTOFF = 50_000
MAX_UNRELATED_FUNDER_FANOUT = 20
MAX_PAYTO_OUTGOING_RECIPIENTS = 500

# Known custodial / bridge funders (public BaseScan tags).
# A common funder of this kind is a confound (arXiv:2607.12575: custodial agent-wallet
# treasuries look like wash pools on the funding signal alone), never evidence of self-dealing.
KNOWN_FUNDER_TAGS: dict[str, str] = {
    "0x05e3a758fdd29d28435019ac453297ea37b61b62": "exchange",
    "0x20fe51a9229eef2cf8ad9e89d91cab9312cf3b7a": "exchange",
    "0x09aea4b2242abc8bb4bb78d537a67a245a7bec64": "bridge",
    # USDC minted straight to the wallet (Circle CCTP bridge-in or a Circle mint): shows up as a
    # Transfer from the zero address. Added in this package; the classifier excludes the zero address
    # from funder matching instead.
    ZERO_ADDRESS: "bridge",
}
FUNDER_CONFOUND_MIN_PAYERS = 2


@dataclass(frozen=True)
class OperatorTestMatch:
    rule: str  # "direct_payto_funder" | "shared_funder" | "single_seller_first_hop"
    pay_to: str
    funder: str
    reason: str


def report_exchange_candidates(
    nonces: dict[str, int],
    funded_payers: dict[str, set[str]],
    outgoing: dict[str, set[str]],
    seller_funders: dict[str, set[str]],
    seller_payers: dict[str, set[str]],
) -> set[str]:
    """Identify high-nonce or high-fan-out funders to exclude from operator-test matching."""
    linked: dict[str, set[str]] = defaultdict(set)
    for seller in seller_payers:
        for f in set(seller_funders.get(seller, ())) | set(outgoing.get(seller, ())):
            linked[f].add(seller)

    candidates: set[str] = set()
    for funder, payers in funded_payers.items():
        if (
            nonces.get(funder, 0) >= HIGH_NONCE_FUNDER_CUTOFF
            or len(outgoing.get(funder, ())) > MAX_PAYTO_OUTGOING_RECIPIENTS
        ):
            candidates.add(funder)
        elif len(payers) > MAX_UNRELATED_FUNDER_FANOUT:
            related = set().union(*(seller_payers[s] for s in linked[funder]))
            if len(payers - related) > MAX_UNRELATED_FUNDER_FANOUT:
                candidates.add(funder)
    return candidates


def compute_funder_confounds(
    payer_funders: dict[str, set[str]],
    funder_total_payers: dict[str, set[str]],
    facilitator_addresses: set[str],
    custodial_or_router: set[str],
    known_tags: dict[str, str] | None = None,
    min_payers: int = FUNDER_CONFOUND_MIN_PAYERS,
    seller_addresses: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Annotate payers whose common funder is a facilitator, exchange, bridge or custodial/router address.

    Annotation only: it never changes a payer's class or forces a wash/script verdict.
    A funder counts when it funded at least ``min_payers`` distinct payers.
    Kinds, in priority order: facilitator, public tag (exchange / bridge), custodial_or_router.
    Seller payTo addresses are never a confound: a seller funding its own payers stays operator evidence.
    """
    tags = KNOWN_FUNDER_TAGS if known_tags is None else known_tags
    fac = {a.lower() for a in facilitator_addresses}
    cust = {a.lower() for a in custodial_or_router}
    sellers = {a.lower() for a in (seller_addresses or ())}
    out: dict[str, dict[str, Any]] = {}
    for payer, funders in payer_funders.items():
        best: tuple[int, str, str] | None = None
        for f in funders:
            f = f.lower()
            n = len(funder_total_payers.get(f, ()))
            if n < min_payers or f in sellers:
                continue
            if f in fac:
                kind = "facilitator"
            elif f in tags:
                kind = tags[f]
            elif f in cust:
                kind = "custodial_or_router"
            else:
                continue
            if best is None or (-n, f) < (-best[0], best[1]):
                best = (n, f, kind)
        if best is not None:
            out[payer.lower()] = {"funder": best[1], "kind": best[2], "payers_funded": best[0]}
    return out


def unrelated_funded_payers(funded_payers, linked_payers, sample_payers) -> set[str]:
    """Funded payers that are in the current sample and do not pay a linked seller.

    A funded payer outside the current sample is unknown, not unrelated: it is ignored, so a
    seller-linked funder does not turn into a "faucet" because it also funded wallets we never
    sampled. Same rule as the classifier (x402-traffic-classifier PR #2).
    """
    sample = set(sample_payers)
    return {p for p in funded_payers if p in sample} - set(linked_payers)


def evaluate_operator_test(
    payer: str,
    paid_pay_tos: set[str],
    payer_funders: set[str],
    pay_to_funders_map: dict[str, set[str]],
    pay_to_funded_map: dict[str, set[str]],
    excluded_funders: set[str] | None = None,
) -> OperatorTestMatch | None:
    """Pure, deterministic check for whether a payer traces to a seller's operator.

    Checked BEFORE human, agent, script, and insufficient_data:
      1. Direct funding from `payTo` (`payTo -> payer`).
      2. Funded from the same non-excluded address that funded `payTo` (`F -> payTo` and `F -> payer`).
      3. Payer has only ever paid that one `payTo` (`len(paid_pay_tos) == 1`) AND shares a
         first-hop funder with it (`payTo -> intermediary -> payer` or `F -> payTo` & `F -> payer`).
    """
    p = payer.lower()
    excl = {ZERO_ADDRESS, USDC_BASE.lower(), p}
    if excluded_funders:
        excl.update(a.lower() for a in excluded_funders)

    norm_paid = sorted({a.lower() for a in paid_pay_tos if a})
    norm_payer_funders = {a.lower() for a in payer_funders if a}

    # 1. Funded directly from any payTo address it paid
    for pt in norm_paid:
        if pt in excl:
            continue
        pt_funded = {a.lower() for a in pay_to_funded_map.get(pt, set())}
        if pt in norm_payer_funders or p in pt_funded:
            return OperatorTestMatch(
                rule="direct_payto_funder",
                pay_to=pt,
                funder=pt,
                reason=f"Operator test: funded directly by seller payTo {pt[:8]}…{pt[-4:]}",
            )

    # 2. Funded from the same address that funded the payTo
    for pt in norm_paid:
        pt_funders = {a.lower() for a in pay_to_funders_map.get(pt, set())}
        shared = sorted((norm_payer_funders & pt_funders) - excl - {pt})
        if shared:
            f = shared[0]
            return OperatorTestMatch(
                rule="shared_funder",
                pay_to=pt,
                funder=f,
                reason=f"Operator test: shares funder {f[:8]}…{f[-4:]} with seller {pt[:8]}…{pt[-4:]}",
            )

    # 3. Single-seller payer sharing a first-hop funder (e.g. payTo -> intermediary -> payer)
    if len(norm_paid) == 1:
        pt = norm_paid[0]
        pt_funded = {a.lower() for a in pay_to_funded_map.get(pt, set())}
        via_intermediary = sorted((norm_payer_funders & pt_funded) - excl - {pt})
        if via_intermediary:
            f = via_intermediary[0]
            return OperatorTestMatch(
                rule="single_seller_first_hop",
                pay_to=pt,
                funder=f,
                reason=(
                    f"Operator test: pays only {pt[:8]}…{pt[-4:]} and shares first-hop funder "
                    f"{f[:8]}…{f[-4:]} funded by payTo"
                ),
            )

    return None
