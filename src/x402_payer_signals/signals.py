"""Pure, typed signal functions and combined organic-share estimator for x402 settlements.

Each signal is a deterministic, documented pure function over public onchain inputs.
Outputs are heuristic estimates ("estimated organic share"), never proof of identity or intent.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Sequence

from .classifier import (
    NEAR_CONSTANT_CADENCE_MAX_CV,
    NEAR_CONSTANT_CADENCE_MIN_PAYMENTS,
    classify_payer,
    extract_payer_features,
    is_near_constant_cadence,
)
from .funding import (
    FUNDER_CONFOUND_MIN_PAYERS,
    ZERO_ADDRESS,
    OperatorTestMatch,
    compute_funder_confounds,
    evaluate_operator_test,
)
from .log_parser import USDC_BASE
from .registry import facilitator_map
from .registry import shared_payto_addresses as shared_payto_registry
from .sellers import (
    ALL_CLASSES,
    compute_top_n_payer_shares,
    compute_top_payer_stats,
    overall_payer_concentration,
)

ESTIMATE_DISCLAIMER = (
    "Heuristic estimate derived exclusively from public onchain data; "
    "not proof of identity, wash trading, or intent."
)


@dataclass(frozen=True)
class CommonFunderSignal:
    fired: bool
    shared_funder_clusters: dict[str, list[str]]
    operator_test_matches: dict[str, dict[str, str]]
    affected_payers: list[str]


@dataclass(frozen=True)
class CircularFlowSignal:
    fired: bool
    cycles: list[list[str]]
    cycle_edges: int
    involved_addresses: list[str]


@dataclass(frozen=True)
class CadenceRegularitySignal:
    fired: bool
    near_constant_cadence: bool
    mechanical_cadence: bool
    payments: int
    median_gap_sec: float | None
    gap_cv: float | None


@dataclass(frozen=True)
class IdenticalAmountsSignal:
    fired: bool
    payments: int
    unique_amounts: int
    amount_uniformity: float
    amount_cv: float
    median_amount_usdc: float


@dataclass(frozen=True)
class PayerConcentrationSignal:
    fired: bool
    basis: str
    total_settlements: int
    distinct_payers: int
    top_payer: str | None
    top_payer_settlements: int
    top_payer_share: float
    top3_payer_share: float
    top10_payer_share: float


@dataclass(frozen=True)
class WalletAgeSignal:
    fired: bool
    age_seconds: int | None
    age_days: float | None
    is_young_wallet: bool | None
    threshold_days: float


@dataclass(frozen=True)
class FunderConfoundSignal:
    fired: bool
    is_confound_only: bool
    confounded_payers: dict[str, dict[str, Any]]
    confounded_count: int


@dataclass(frozen=True)
class CombinedScore:
    estimated_organic_share: float | None
    estimated_organic_settlement_share: float | None
    total_settlements: int
    total_payers: int
    classified_payers: int
    insufficient_data_payers: int
    payer_counts: dict[str, int]
    signals_fired: list[str]
    signal_details: dict[str, Any]
    funder_confounds: dict[str, dict[str, Any]]
    payer_concentration: dict[str, Any]
    summary: str
    payer_classes: dict[str, str] = field(default_factory=dict)  # per-address; never in to_aggregate_dict
    disclaimer: str = ESTIMATE_DISCLAIMER

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_aggregate_dict(self) -> dict[str, Any]:
        """Counts and shares only: no wallet address appears anywhere in the output."""
        d = self.signal_details
        cf = d["common_funder"]
        cad = d["cadence_regularity"]
        conf = d["funder_confound"]
        kinds: dict[str, int] = {}
        for v in self.funder_confounds.values():
            kinds[v["kind"]] = kinds.get(v["kind"], 0) + 1
        return {
            "estimated_organic_share": self.estimated_organic_share,
            "estimated_organic_settlement_share": self.estimated_organic_settlement_share,
            "total_settlements": self.total_settlements,
            "total_payers": self.total_payers,
            "classified_payers": self.classified_payers,
            "insufficient_data_payers": self.insufficient_data_payers,
            "payer_counts": dict(self.payer_counts),
            "signals_fired": list(self.signals_fired),
            "signals": {
                "common_funder": {
                    "fired": cf["fired"],
                    "shared_funder_clusters": len(cf["shared_funder_clusters"]),
                    "payers_in_shared_funder_clusters": len(
                        set().union(*map(set, cf["shared_funder_clusters"].values()))
                    ) if cf["shared_funder_clusters"] else 0,
                    "operator_test_matches": len(cf["operator_test_matches"]),
                },
                "circular_flow": {
                    "fired": d["circular_flow"]["fired"],
                    "cycles": len(d["circular_flow"]["cycles"]),
                    "addresses_in_cycles": len(d["circular_flow"]["involved_addresses"]),
                },
                "cadence_regularity": {
                    "fired": cad["fired"],
                    "near_constant_cadence_payers": len(cad["near_constant_cadence_payers"]),
                    "mechanical_cadence_payers": len(cad["mechanical_cadence_payers"]),
                },
                "identical_amounts": {
                    "fired": d["identical_amounts"]["fired"],
                    "payers": len(d["identical_amounts"]["payers"]),
                },
                "payer_concentration": {
                    k: v for k, v in d["payer_concentration"].items() if k != "top_payer"
                },
                "wallet_age": {
                    k: (len(v) if k == "young_wallets" else v) for k, v in d["wallet_age"].items()
                },
                "funder_confound": {
                    "fired": conf["fired"],
                    "confounded_payers": conf["confounded_count"],
                    "by_kind": dict(sorted(kinds.items())),
                    "is_confound_only": True,
                },
            },
            "summary": self.summary,
            "disclaimer": self.disclaimer,
        }


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _get_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _settlement_to_dict(s: Any) -> dict[str, Any]:
    if isinstance(s, dict):
        return {
            "tx_hash": str(s.get("tx_hash") or "").lower(),
            "block_number": int(s.get("block_number") or 0),
            "timestamp": int(s.get("timestamp") or 0),
            "payer": str(s.get("payer") or "").lower(),
            "pay_to": str(s.get("pay_to") or "").lower(),
            "amount_usdc": float(s.get("amount_usdc") or 0.0),
            "facilitator": str(s.get("facilitator") or "Unknown"),
            "facilitator_address": str(s.get("facilitator_address") or "").lower(),
            "method": str(s.get("method") or "transferWithAuthorization"),
        }
    return {
        "tx_hash": str(getattr(s, "tx_hash", "") or "").lower(),
        "block_number": int(getattr(s, "block_number", 0) or 0),
        "timestamp": int(getattr(s, "timestamp", 0) or 0),
        "payer": str(getattr(s, "payer", "") or "").lower(),
        "pay_to": str(getattr(s, "pay_to", "") or "").lower(),
        "amount_usdc": float(getattr(s, "amount_usdc", 0.0) or 0.0),
        "facilitator": str(getattr(s, "facilitator", "Unknown") or "Unknown"),
        "facilitator_address": str(getattr(s, "facilitator_address", "") or "").lower(),
        "method": str(getattr(s, "method", "transferWithAuthorization") or "transferWithAuthorization"),
    }


def detect_common_funder(
    payer_funders: dict[str, set[str]],
    paid_pay_tos_by_payer: dict[str, set[str]] | None = None,
    pay_to_funders_map: dict[str, set[str]] | None = None,
    pay_to_funded_map: dict[str, set[str]] | None = None,
    excluded_funders: set[str] | None = None,
    min_payers: int = 2,
) -> CommonFunderSignal:
    """Detect payers sharing a non-excluded common funder or tracing to a seller operator.

    Always excludes the zero address and the USDC contract; pass the classifier's baseline filter
    (facilitators and high-nonce / high-fan-out funders) in ``excluded_funders``. Tagged exchanges
    and bridges are NOT excluded by default: ``detect_funder_confound`` annotates them instead, so
    the annotation can never take a payer out of a verdict it would otherwise get.
    """
    excl = {ZERO_ADDRESS, USDC_BASE}
    if excluded_funders:
        excl.update(a.lower() for a in excluded_funders)

    funder_to_payers: dict[str, set[str]] = defaultdict(set)
    for payer, funders in payer_funders.items():
        p = payer.lower()
        for f in funders:
            fl = f.lower()
            if fl and fl not in excl:
                funder_to_payers[fl].add(p)

    clusters = {
        f: sorted(ps)
        for f, ps in sorted(funder_to_payers.items())
        if len(ps) >= min_payers
    }

    op_matches: dict[str, dict[str, str]] = {}
    if paid_pay_tos_by_payer is not None:
        pt_funders = pay_to_funders_map or {}
        pt_funded = pay_to_funded_map or {}
        for payer, paid_pts in paid_pay_tos_by_payer.items():
            m: OperatorTestMatch | None = evaluate_operator_test(
                payer=payer,
                paid_pay_tos=paid_pts,
                payer_funders=payer_funders.get(payer, set()) | payer_funders.get(payer.lower(), set()),
                pay_to_funders_map=pt_funders,
                pay_to_funded_map=pt_funded,
                excluded_funders=excl,
            )
            if m is not None:
                op_matches[payer.lower()] = {
                    "rule": m.rule,
                    "pay_to": m.pay_to,
                    "funder": m.funder,
                    "reason": m.reason,
                }

    affected = sorted(set().union(*clusters.values()) | set(op_matches.keys())) if (clusters or op_matches) else []
    return CommonFunderSignal(
        fired=bool(clusters or op_matches),
        shared_funder_clusters=clusters,
        operator_test_matches=op_matches,
        affected_payers=affected,
    )


def detect_circular_flow(
    transfers: Iterable[Any],
    max_cycle_len: int = 3,
    min_round_trips: int = 1,
) -> CircularFlowSignal:
    """Detect directed circular USDC flows (e.g. A -> B -> A or A -> B -> C -> A).

    Accepts settlements or transfer dicts/objects with ``payer``/``from`` and ``pay_to``/``to``.
    Self-loops (A -> A) and 2/3-hop directed cycles are reported deterministically.
    """
    adj: dict[str, set[str]] = defaultdict(set)
    edge_counts: dict[tuple[str, str], int] = defaultdict(int)

    for item in transfers:
        src = str(_get_field(item, "from", None) or _get_field(item, "payer", "") or "").lower()
        dst = str(_get_field(item, "to", None) or _get_field(item, "pay_to", "") or "").lower()
        if not src or not dst:
            continue
        adj[src].add(dst)
        edge_counts[(src, dst)] += 1

    seen_canonical: set[tuple[str, ...]] = set()
    cycles: list[list[str]] = []

    def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
        min_idx = min(range(len(nodes)), key=lambda i: nodes[i])
        return tuple(nodes[min_idx:] + nodes[:min_idx])

    for start in sorted(adj.keys()):
        # Self-loop A -> A
        if start in adj[start]:
            canon = (start,)
            if canon not in seen_canonical:
                seen_canonical.add(canon)
                cycles.append([start, start])

        # Bounded DFS for cycles of length 2 .. max_cycle_len
        stack: list[tuple[str, list[str]]] = [(nxt, [start, nxt]) for nxt in sorted(adj[start]) if nxt != start]
        while stack:
            curr, path = stack.pop()
            if len(path) > max_cycle_len:
                continue
            for nxt in sorted(adj.get(curr, ())):
                if nxt == start and len(path) >= 2:
                    canon = _canonical_cycle(path)
                    if canon not in seen_canonical:
                        seen_canonical.add(canon)
                        cycles.append(path + [start])
                elif nxt not in path and len(path) < max_cycle_len:
                    stack.append((nxt, path + [nxt]))

    cycle_edges = 0
    involved: set[str] = set()
    for cyc in cycles:
        involved.update(cyc)
        for i in range(len(cyc) - 1):
            cycle_edges += edge_counts.get((cyc[i], cyc[i + 1]), 0)

    fired = len(cycles) >= min_round_trips
    return CircularFlowSignal(
        fired=fired,
        cycles=cycles,
        cycle_edges=cycle_edges,
        involved_addresses=sorted(involved),
    )


def detect_cadence_regularity(
    timestamps: Sequence[int],
    min_payments_near_constant: int = NEAR_CONSTANT_CADENCE_MIN_PAYMENTS,
    max_near_constant_cv: float = NEAR_CONSTANT_CADENCE_MAX_CV,
    max_mechanical_cv: float = 0.45,
) -> CadenceRegularitySignal:
    """Compute inter-payment interval CV and flag near-constant or mechanical cadence."""
    ordered = sorted(int(t) for t in timestamps)
    n = len(ordered)
    if n < 2:
        return CadenceRegularitySignal(
            fired=False,
            near_constant_cadence=False,
            mechanical_cadence=False,
            payments=n,
            median_gap_sec=None,
            gap_cv=None,
        )

    gaps = [ordered[i] - ordered[i - 1] for i in range(1, n)]
    sorted_gaps = sorted(float(g) for g in gaps)
    mid = len(sorted_gaps) // 2
    med = sorted_gaps[mid] if len(sorted_gaps) % 2 == 1 else (sorted_gaps[mid - 1] + sorted_gaps[mid]) / 2.0
    median_gap = round(med, 2)

    gap_cv: float | None = None
    if len(gaps) >= 2:
        mean_g = sum(gaps) / len(gaps)
        if mean_g > 0:
            var = sum((g - mean_g) ** 2 for g in gaps) / len(gaps)
            gap_cv = round(math.sqrt(var) / mean_g, 4)
        else:
            gap_cv = 0.0

    near_const = (
        gap_cv is not None
        and n >= min_payments_near_constant
        and gap_cv < max_near_constant_cv
    )
    mechanical = (
        gap_cv is not None
        and n >= min_payments_near_constant
        and gap_cv <= max_mechanical_cv
    )
    return CadenceRegularitySignal(
        fired=near_const or mechanical,
        near_constant_cadence=near_const,
        mechanical_cadence=mechanical,
        payments=n,
        median_gap_sec=median_gap,
        gap_cv=gap_cv,
    )


def detect_identical_amounts(
    amounts: Sequence[float],
    min_payments: int = 4,
    uniformity_threshold: float = 0.85,
) -> IdenticalAmountsSignal:
    """Detect repeated identical or near-identical payment amounts (amounts rounded to 4 decimals)."""
    vals = [float(a) for a in amounts]
    n = len(vals)
    if n == 0:
        return IdenticalAmountsSignal(
            fired=False,
            payments=0,
            unique_amounts=0,
            amount_uniformity=0.0,
            amount_cv=0.0,
            median_amount_usdc=0.0,
        )

    rounded = {round(a, 4) for a in vals}
    sorted_vals = sorted(vals)
    mid = n // 2
    med = sorted_vals[mid] if n % 2 == 1 else (sorted_vals[mid - 1] + sorted_vals[mid]) / 2.0

    if n == 1:
        uniformity = 0.0
        cv = 0.0
    else:
        uniformity = round(1.0 - (len(rounded) - 1) / (n - 1), 4)
        mean_a = sum(vals) / n
        if mean_a > 0:
            var_a = sum((a - mean_a) ** 2 for a in vals) / n
            cv = round(math.sqrt(var_a) / mean_a, 4)
        else:
            cv = 0.0

    # Same rule as the classifier's amount-uniformity feature: >= 4 payments and uniformity >= 0.85.
    fired = n >= min_payments and uniformity >= uniformity_threshold
    return IdenticalAmountsSignal(
        fired=fired,
        payments=n,
        unique_amounts=len(rounded),
        amount_uniformity=uniformity,
        amount_cv=cv,
        median_amount_usdc=round(med, 6),
    )


def detect_payer_concentration(
    payer_settlement_counts: dict[str, int],
    total_settlements: int | None = None,
    top1_threshold: float = 0.50,
    top3_threshold: float = 0.80,
) -> PayerConcentrationSignal:
    """Compute top-1/3/10 payer share using total_settlements as denominator."""
    norm_counts: dict[str, int] = defaultdict(int)
    for p, c in payer_settlement_counts.items():
        if p:
            norm_counts[p.lower()] += int(c)

    total = sum(norm_counts.values()) if total_settlements is None else int(total_settlements)
    top_payer, top_count, top1 = compute_top_payer_stats(norm_counts, total)
    top_n = compute_top_n_payer_shares(norm_counts, total)
    top3 = top_n["top3_payer_share"]
    top10 = top_n["top10_payer_share"]

    fired = total > 0 and (top1 >= top1_threshold or (len(norm_counts) > 3 and top3 >= top3_threshold))
    return PayerConcentrationSignal(
        fired=fired,
        basis="settlements",
        total_settlements=total,
        distinct_payers=len(norm_counts),
        top_payer=top_payer,
        top_payer_settlements=top_count,
        top_payer_share=top1,
        top3_payer_share=top3,
        top10_payer_share=top10,
    )


def detect_wallet_age(
    first_seen_ts: int | None,
    reference_ts: int,
    young_threshold_days: float = 7.0,
) -> WalletAgeSignal:
    """Evaluate wallet age at ``reference_ts`` from its earliest observed activity timestamp."""
    if first_seen_ts is None or first_seen_ts <= 0:
        return WalletAgeSignal(
            fired=False,
            age_seconds=None,
            age_days=None,
            is_young_wallet=None,
            threshold_days=young_threshold_days,
        )
    age_sec = max(0, int(reference_ts) - int(first_seen_ts))
    age_days = round(age_sec / 86400.0, 2)
    is_young = age_days < young_threshold_days
    return WalletAgeSignal(
        fired=is_young,
        age_seconds=age_sec,
        age_days=age_days,
        is_young_wallet=is_young,
        threshold_days=young_threshold_days,
    )


def detect_funder_confound(
    payer_funders: dict[str, set[str]],
    funder_total_payers: dict[str, set[str]] | None = None,
    facilitator_addresses: set[str] | None = None,
    custodial_or_router: set[str] | None = None,
    known_tags: dict[str, str] | None = None,
    min_payers: int = FUNDER_CONFOUND_MIN_PAYERS,
    seller_addresses: set[str] | None = None,
) -> FunderConfoundSignal:
    """Annotate common-funder confounds (exchange, bridge, facilitator, custodial/router).

    Confound annotation only: ``is_confound_only`` is always True and never forces a wash/script verdict.
    """
    if funder_total_payers is None:
        derived: dict[str, set[str]] = defaultdict(set)
        for payer, funders in payer_funders.items():
            for f in funders:
                derived[f.lower()].add(payer.lower())
        funder_totals = derived
    else:
        funder_totals = {f.lower(): {p.lower() for p in ps} for f, ps in funder_total_payers.items()}

    confounds = compute_funder_confounds(
        payer_funders=payer_funders,
        funder_total_payers=funder_totals,
        facilitator_addresses=facilitator_addresses or set(),
        custodial_or_router=custodial_or_router or set(),
        known_tags=known_tags,
        min_payers=min_payers,
        seller_addresses=seller_addresses,
    )
    return FunderConfoundSignal(
        fired=bool(confounds),
        is_confound_only=True,
        confounded_payers=confounds,
        confounded_count=len(confounds),
    )


def score_settlements(
    settlements: Iterable[Any],
    payer_funders: dict[str, set[str]] | None = None,
    pay_to_funders_map: dict[str, set[str]] | None = None,
    pay_to_funded_map: dict[str, set[str]] | None = None,
    wallet_codes: dict[str, str] | None = None,
    non_x402_nonces: dict[str, int] | None = None,
    wallet_first_seen_ts: dict[str, int] | None = None,
    facilitator_addresses: set[str] | None = None,
    custodial_or_router: set[str] | None = None,
    shared_payto_addresses: Iterable[str] | dict[str, Any] | None = None,
    covered_utc_hours: int = 24,
    extra_transfers: Iterable[Any] | None = None,
    wallet_age_censored: Iterable[str] | None = None,
    annotate_confounds: bool = True,
) -> CombinedScore:
    """Run the full x402 payer judgment engine and all 7 signals on a settlement collection.

    ``shared_payto_addresses`` defaults to the bundled shared-payTo registry. ``covered_utc_hours`` is
    the number of UTC hours the sampling window covered (24 for a daily sample). ``extra_transfers``
    (``from``/``to`` dicts, e.g. funding edges) join settlements in the circular-flow graph.
    ``wallet_age_censored`` lists payers known to be older than the funding lookback.
    ``annotate_confounds=False`` skips the confound annotation; classes are identical either way.

    Returns a ``CombinedScore`` worded as an estimate ("estimated organic share"), never proof.
    """
    rows = []
    seen_keys: set[tuple[str, str, str, float]] = set()
    for raw in settlements:
        r = _settlement_to_dict(raw)
        if not (r["payer"] and r["pay_to"]):
            continue
        if r["tx_hash"]:
            key = (r["tx_hash"], r["payer"], r["pay_to"], r["amount_usdc"])
            if key in seen_keys:  # same dedupe key as log_parser.deduplicate_settlements
                continue
            seen_keys.add(key)
        rows.append(r)
    if shared_payto_addresses is None:
        shared_payto_addresses = shared_payto_registry()

    by_payer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    paid_pay_tos_by_payer: dict[str, set[str]] = defaultdict(set)
    seller_addresses: set[str] = set()
    # Registered x402 facilitators are always confounds, never common-funder evidence.
    fac_addrs: set[str] = set(facilitator_map()) | {a.lower() for a in (facilitator_addresses or ())}
    payer_counts_raw: dict[str, int] = defaultdict(int)

    for r in rows:
        by_payer[r["payer"]].append(r)
        paid_pay_tos_by_payer[r["payer"]].add(r["pay_to"])
        seller_addresses.add(r["pay_to"])
        if r["facilitator_address"]:
            fac_addrs.add(r["facilitator_address"])
        payer_counts_raw[r["payer"]] += 1

    norm_payer_funders = {k.lower(): {f.lower() for f in vs} for k, vs in (payer_funders or {}).items()}
    norm_codes = {k.lower(): v for k, v in (wallet_codes or {}).items()}
    norm_nonces = {k.lower(): int(v) for k, v in (non_x402_nonces or {}).items()}
    norm_first_seen = {k.lower(): int(v) for k, v in (wallet_first_seen_ts or {}).items()}

    # 1. Funder confounds: annotation only. Nothing below reads confound_sig, so computing it (or
    #    not) cannot change a common-funder cluster, an operator-test match or a class.
    if annotate_confounds:
        confound_sig = detect_funder_confound(
            payer_funders=norm_payer_funders,
            facilitator_addresses=fac_addrs,
            custodial_or_router=custodial_or_router,
            seller_addresses=seller_addresses,
        )
    else:
        confound_sig = FunderConfoundSignal(False, True, {}, 0)
    # Baseline exclusion, as in the classifier before its funder_confound change: zero address,
    # USDC, facilitators and the high-nonce / high-fan-out filter. Tagged exchanges/bridges are
    # not excluded here (an exchange hot wallet is caught by the nonce filter).
    excluded_for_op = (
        {ZERO_ADDRESS, USDC_BASE} | fac_addrs | {a.lower() for a in (custodial_or_router or ())}
    )

    # 2. Common funder & operator-test signal
    common_funder_sig = detect_common_funder(
        payer_funders=norm_payer_funders,
        paid_pay_tos_by_payer=paid_pay_tos_by_payer,
        pay_to_funders_map=pay_to_funders_map,
        pay_to_funded_map=pay_to_funded_map,
        excluded_funders=excluded_for_op,
    )

    # 3. Circular flow signal (settlement edges plus any supplied funding/transfer edges)
    circular_sig = detect_circular_flow(list(rows) + list(extra_transfers or ()))

    # 4. Payer concentration signal
    concentration_dict = overall_payer_concentration(rows)
    concentration_sig = detect_payer_concentration(payer_counts_raw, len(rows))

    # 5. Per-payer classification + cadence / identical amounts / wallet age signals
    class_counts = {c: 0 for c in ALL_CLASSES}
    payer_classes: dict[str, str] = {}
    settlements_by_class = {c: 0 for c in ALL_CLASSES}
    near_constant_payers: list[str] = []
    mechanical_cadence_payers: list[str] = []
    identical_amount_payers: list[str] = []
    young_wallets: list[str] = []
    wallet_ages_days: list[float] = []
    censored = {a.lower() for a in (wallet_age_censored or ())}

    for payer, p_rows in sorted(by_payer.items()):
        op_match = common_funder_sig.operator_test_matches.get(payer)
        op_reason = op_match["reason"] if op_match else None

        features = extract_payer_features(
            address=payer,
            settlements=p_rows,
            wallet_code=norm_codes.get(payer, "0x"),
            non_x402_tx_count=norm_nonces.get(payer, 0),
            operator_test_reason=op_reason,
            shared_payto_addresses=shared_payto_addresses,
        )
        classified = classify_payer(features, covered_utc_hours=covered_utc_hours)
        cls = classified.payer_class
        class_counts[cls] += 1
        payer_classes[payer] = cls
        settlements_by_class[cls] += len(p_rows)

        cad = detect_cadence_regularity([r["timestamp"] for r in p_rows])
        if is_near_constant_cadence(classified) or cad.near_constant_cadence:
            near_constant_payers.append(payer)
        if cad.mechanical_cadence:
            mechanical_cadence_payers.append(payer)

        amt_sig = detect_identical_amounts([r["amount_usdc"] for r in p_rows])
        if amt_sig.fired:
            identical_amount_payers.append(payer)

        if payer in norm_first_seen and payer not in censored:
            # Age at the payer's first settlement in the sample.
            first_pay_ts = min(r["timestamp"] for r in p_rows)
            age_sig = detect_wallet_age(norm_first_seen[payer], first_pay_ts)
            if age_sig.age_days is not None:
                wallet_ages_days.append(age_sig.age_days)
            if age_sig.fired:
                young_wallets.append(payer)

    classified_total = (
        class_counts["operator_test"]
        + class_counts["human"]
        + class_counts["agent"]
        + class_counts["script"]
    )
    organic_payers = class_counts["human"] + class_counts["agent"]
    est_organic_share = round(organic_payers / classified_total, 4) if classified_total > 0 else None

    classified_settlements = (
        settlements_by_class["operator_test"]
        + settlements_by_class["human"]
        + settlements_by_class["agent"]
        + settlements_by_class["script"]
    )
    organic_settlements = settlements_by_class["human"] + settlements_by_class["agent"]
    est_organic_settlement_share = (
        round(organic_settlements / classified_settlements, 4) if classified_settlements > 0 else None
    )

    signals_fired: list[str] = []
    if common_funder_sig.fired:
        signals_fired.append("common_funder")
    if circular_sig.fired:
        signals_fired.append("circular_flow")
    if near_constant_payers or mechanical_cadence_payers:
        signals_fired.append("cadence_regularity")
    if identical_amount_payers:
        signals_fired.append("identical_amounts")
    if concentration_sig.fired:
        signals_fired.append("payer_concentration")
    if young_wallets:
        signals_fired.append("wallet_age")
    if confound_sig.fired:
        signals_fired.append("funder_confound_annotation")

    if est_organic_share is not None:
        summary = (
            f"Estimated organic share: {est_organic_share:.1%} of classified payers "
            f"({organic_payers}/{classified_total}; {class_counts['insufficient_data']} insufficient_data)."
        )
    else:
        summary = (
            f"Estimated organic share: unavailable (0/{len(by_payer)} payers met the minimum sample gate)."
        )

    return CombinedScore(
        estimated_organic_share=est_organic_share,
        estimated_organic_settlement_share=est_organic_settlement_share,
        total_settlements=len(rows),
        total_payers=len(by_payer),
        classified_payers=classified_total,
        insufficient_data_payers=class_counts["insufficient_data"],
        payer_counts=class_counts,
        signals_fired=signals_fired,
        signal_details={
            "common_funder": asdict(common_funder_sig),
            "circular_flow": asdict(circular_sig),
            "cadence_regularity": {
                "fired": bool(near_constant_payers or mechanical_cadence_payers),
                "near_constant_cadence_payers": near_constant_payers,
                "mechanical_cadence_payers": mechanical_cadence_payers,
            },
            "identical_amounts": {
                "fired": bool(identical_amount_payers),
                "payers": identical_amount_payers,
            },
            "payer_concentration": asdict(concentration_sig),
            "wallet_age": {
                "fired": bool(young_wallets),
                "young_wallets": young_wallets,
                "checked_wallets": len(wallet_ages_days) + len(censored & set(by_payer)),
                "older_than_lookback": len(censored & set(by_payer)),
                "median_age_days": round(_median(wallet_ages_days), 2) if wallet_ages_days else None,
                "young_threshold_days": 7.0,
            },
            "funder_confound": asdict(confound_sig),
        },
        funder_confounds=confound_sig.confounded_payers,
        payer_concentration=concentration_dict,
        summary=summary,
        payer_classes=payer_classes,
    )


def score_settlements_with_funding(
    settlements: Iterable[Any],
    funding_report: dict[str, Any],
    **kwargs: Any,
) -> CombinedScore:
    """``score_settlements`` with funders, wallet ages, bytecode, nonces and fan-out filters taken
    from a funding report produced by ``x402-signals fetch`` (schema ``x402-payer-signals/funding@1``)."""
    from .funding_lookup import funding_report_to_score_kwargs

    merged = funding_report_to_score_kwargs(funding_report)
    merged.update(kwargs)
    return score_settlements(settlements, **merged)
