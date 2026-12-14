"""Transparent heuristic classifier for x402 Base payers: operator_test / human / agent / script / insufficient_data.

IMPORTANT: Output labels are behavioral heuristics derived exclusively from public
onchain data — NEVER real-world identities.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SHARED_PAYTO_SPEND_THRESHOLD = 0.50


def load_shared_payto(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load known shared multi-agent payTo addresses keyed by lowercase address."""
    if not path or not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    entries = raw.get("addresses", []) if isinstance(raw, dict) else []
    if not isinstance(entries, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        addr = str(item.get("address") or "").strip().lower()
        if not addr:
            continue
        out[addr] = {
            "address": addr,
            "name": str(item.get("name") or "").strip() or None,
            "label": str(item.get("label") or "").strip() or "Multi-agent house address",
            "agent_count": int(item["agent_count"]) if item.get("agent_count") is not None else None,
            "network": str(item.get("network") or "eip155:8453").strip(),
            "url": str(item.get("url") or "").strip() or None,
            "evidence_urls": list(item.get("evidence_urls") or []),
            "verified_date": str(item.get("verified_date") or "").strip() or None,
        }
    return out


HEURISTIC_VERSION = "2.0.0"
METHOD_VERSION_NOTE = (
    "Method v2, Dec 2026: adds operator-test bucket, dependent-call proxy, "
    "and timing/amount/payTo variance"
)
MIN_PAYMENTS_FOR_CLASSIFICATION = 3
DEPENDENT_CALL_MAX_GAP_SEC = 12
DEPENDENT_CALL_PAUSE_SEC = 30
HOUR_SPREAD_HIGH_FRACTION = 0.60
HOUR_SPREAD_MOD_FRACTION = 0.35
HOUR_SPREAD_LOW_FRACTION = 0.25
HOUR_SPREAD_MIN_HOURS = 4
HOUR_SPREAD_MIN_PAYMENTS = 6
HOUR_SPREAD_FORMULA = (
    "distinct_utc_hours >= min(H, max(4, ceil(0.60 * H))) and payments >= 6 "
    "(where H = distinct UTC hours covered by the sample)"
)

# Near-constant cadence: inter-payment gap CV below 1% over >= 8 payments. For scale, the Polygon
# wash wallets reported by Four Pillars (2026-02-10) ran at a daily CV of 0.5%. Reported as a count
# alongside the existing gap_cv field; it does not add to any class score.
NEAR_CONSTANT_CADENCE_MAX_CV = 0.01
NEAR_CONSTANT_CADENCE_MIN_PAYMENTS = 8
NEAR_CONSTANT_CADENCE_RULE = "gap_cv < 0.01 and payments >= 8 (gap_cv = CV of inter-payment intervals)"


def is_near_constant_cadence(payer: dict[str, Any] | Any) -> bool:
    """True when a payer's inter-payment interval CV is below 1% over >= 8 payments."""
    get = payer.get if isinstance(payer, dict) else (lambda k, d=None: getattr(payer, k, d))
    cv = get("gap_cv")
    return (
        cv is not None
        and int(get("payments", 0) or 0) >= NEAR_CONSTANT_CADENCE_MIN_PAYMENTS
        and float(cv) < NEAR_CONSTANT_CADENCE_MAX_CV
    )


def hour_spread_threshold(covered_utc_hours: int) -> int:
    """Compute the scaled 24/7 distinct-UTC-hour threshold for a sample covering H UTC hours."""
    covered = max(1, min(24, int(covered_utc_hours)))
    return min(covered, max(HOUR_SPREAD_MIN_HOURS, math.ceil(HOUR_SPREAD_HIGH_FRACTION * covered)))


HEURISTIC_RULES = [
    {
        "id": "operator_test",
        "signal": "Operator-test funding trace (checked first)",
        "description": (
            "Checked before human, agent, and script: a payer lands in operator test when public Base USDC "
            "funding traces to the seller's own operator (funded directly by payTo, funded by the same non-CEX "
            "address that funded payTo, or pays only that one payTo while sharing a first-hop funder with it). "
            "Scoped on public RPC to qualifying sellers with >= 5 distinct payers."
        ),
    },
    {
        "id": "minimum_sample_gate",
        "signal": "Minimum sample gate (insufficient data)",
        "description": (
            "Payers with <= 2 observed payments in the sampled window are labeled insufficient data "
            "and excluded from human / agent / script / operator test percentage shares to prevent low-frequency "
            "default bias from inflating any behavioral class."
        ),
    },
    {
        "id": "wallet_type",
        "signal": "Wallet bytecode (eth_getCode)",
        "description": (
            "EOA (0x) vs EIP-7702 delegated EOA (0xef0100...) vs Smart Contract Wallet. "
            "Smart wallets (e.g. Coinbase Smart Wallet / Safe / ERC-4337) lean slightly toward "
            "human or managed-agent apps; raw EOAs with zero non-x402 nonce lean toward headless scripts/agents."
        ),
    },
    {
        "id": "non_x402_activity",
        "signal": "Non-x402 Base nonce (eth_getTransactionCount)",
        "description": (
            "Because x402 facilitators sponsor gas for EIP-3009 settlements, x402 payments do NOT "
            "increment the payer's Base nonce. High non-x402 nonce (>= 25) indicates a general-purpose "
            "human wallet; 0-2 nonce with repeated x402 activity indicates a dedicated agent or script wallet."
        ),
    },
    {
        "id": "cadence_regularity",
        "signal": "Inter-payment cadence & regularity (CV of intervals)",
        "description": (
            "Automated cron/polling scripts exhibit very tight or mechanical inter-payment intervals "
            "(gap CV <= 0.45 with >= 8 payments, or median gap <= 90s with >= 4 payments). "
            "AI agents show bursty, task-driven clusters across multiple resources."
        ),
    },
    {
        "id": "hour_of_day_spread",
        "signal": "Sample-scaled UTC hour-of-day spread (24/7 coverage)",
        "description": (
            "Scaled to H, the number of distinct UTC hours actually covered by the sampling windows: "
            "24/7 operation fires when distinct_utc_hours >= min(H, max(4, ceil(0.60 * H))) with >= 6 payments "
            "(e.g. >= 5 of 8 covered hours, or >= 15 of 24 hours). Low-spread wallets active in <= max(2, floor(0.25 * H)) "
            "hours with <= 5 payments lean human."
        ),
    },
    {
        "id": "amount_uniformity",
        "signal": "Payment amount uniformity & micro-payment profile",
        "description": (
            "Scripts typically repeat the exact same micropayment amount (uniformity >= 0.85 "
            "and median <= $0.05). Agents vary amounts across API calls or pay moderate tool-call fees; "
            "humans more often make sporadic, larger, or varied purchases."
        ),
    },
    {
        "id": "counterparty_diversity",
        "signal": "Counterparty (payTo) diversity",
        "description": (
            "Single-endpoint hammering (1 unique payTo over >= 6 payments) strongly signals a script "
            "or benchmark bot. Multi-service discovery (>= 3 unique payTo endpoints) with programmatic "
            "patterns signals an autonomous AI agent. Some marketplaces route many agents to one shared "
            "receiving address (e.g. PayAPI House), so distinct payTo count is a lower bound and low "
            "payTo diversity is neutralized when >50% of spend goes to known shared addresses."
        ),
    },
    {
        "id": "dependent_call_proxy",
        "signal": "Dependent-call proxy & timing/amount/payTo variance",
        "description": (
            "Combines timing regularity (gap CV and hour-of-day concentration across days), amount variance (CV), "
            "payTo endpoint-proxy variance, and dependent-call bursts (2+ payments to the same payTo with different "
            "amounts within ~10s followed by a >= 30s pause): regular, same-amount single-payTo patterns lean script, "
            "while varied-amount, multi-payTo or dependent bursts lean agent. Only payTo and amount—not the HTTP "
            "endpoint—appear on-chain, so this is a proxy. Known limit: failed calls never settle on-chain, so retry "
            "and fallback behaviour is out of scope."
        ),
    },
]


@dataclass
class PayerFeatures:
    address: str
    wallet_type: str  # "eoa" | "eip7702" | "smart_wallet"
    non_x402_tx_count: int
    payments: int
    usdc_volume: float
    median_amount_usdc: float
    amount_uniformity: float  # 1 - (unique_rounded_amounts - 1) / max(payments - 1, 1)
    amount_cv: float  # std / mean of payment amounts (0.0 when uniform)
    unique_pay_to: int
    pay_to_diversity: float  # unique_pay_to / payments
    distinct_utc_hours: int
    distinct_utc_days: int
    hour_concentration: float  # max fraction of payments falling in a single UTC hour
    median_gap_sec: float | None
    gap_cv: float | None
    first_seen: str
    last_seen: str
    primary_facilitator: str
    facilitators: list[str]
    top_pay_to: str
    dependent_call_bursts: int = 0
    operator_test_reason: str | None = None
    shared_payto_spend_share: float = 0.0


@dataclass
class ClassifiedPayer:
    address: str
    payer_class: str  # "operator_test" | "human" | "agent" | "script" | "insufficient_data"
    confidence: float  # 0.0 for insufficient_data, else 0.35 .. 0.95
    scores: dict[str, float]
    reasons: list[str]
    wallet_type: str
    non_x402_tx_count: int
    payments: int
    usdc_volume: float
    median_amount_usdc: float
    unique_pay_to: int
    distinct_utc_hours: int
    first_seen: str
    last_seen: str
    facilitator: str
    facilitators: list[str]
    top_pay_to: str
    dependent_call_bursts: int = 0
    hour_concentration: float = 0.0
    amount_cv: float = 0.0
    gap_cv: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["class"] = d.pop("payer_class")
        return d


def classify_wallet_bytecode(code_hex: str | None) -> str:
    """Classify eth_getCode output into 'eoa', 'eip7702', or 'smart_wallet'."""
    if not code_hex:
        return "eoa"
    cleaned = code_hex.strip().lower()
    if cleaned in ("0x", "0x0", ""):
        return "eoa"
    if cleaned.startswith("0xef0100"):
        return "eip7702"
    return "smart_wallet"


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 == 1 else (s[mid - 1] + s[mid]) / 2.0


def count_dependent_call_bursts(ordered: list[dict[str, Any]]) -> int:
    """Count search-then-detail dependent-call proxy bursts in chronologically ordered settlements.

    A burst is 2+ consecutive payments by the same payer to the same `pay_to` with at least 2
    distinct rounded amounts within <= DEPENDENT_CALL_MAX_GAP_SEC (~10s), followed by a pause
    (>= DEPENDENT_CALL_PAUSE_SEC before the next payment, or end of the observed sequence).
    """
    n = len(ordered)
    if n < 2:
        return 0
    bursts = 0
    i = 0
    while i < n:
        pt = str(ordered[i].get("pay_to") or "").lower()
        k = i
        while k + 1 < n:
            next_pt = str(ordered[k + 1].get("pay_to") or "").lower()
            dt = int(ordered[k + 1]["timestamp"]) - int(ordered[k]["timestamp"])
            if next_pt == pt and 0 <= dt <= DEPENDENT_CALL_MAX_GAP_SEC:
                k += 1
            else:
                break
        if k > i:
            distinct_amts = {round(float(ordered[m]["amount_usdc"]), 6) for m in range(i, k + 1)}
            has_pause = (k == n - 1) or (
                int(ordered[k + 1]["timestamp"]) - int(ordered[k]["timestamp"]) >= DEPENDENT_CALL_PAUSE_SEC
            )
            if len(distinct_amts) >= 2 and has_pause:
                bursts += 1
        i = k + 1
    return bursts


def extract_payer_features(
    address: str,
    settlements: list[dict[str, Any]],
    wallet_code: str | None = "0x",
    non_x402_tx_count: int = 0,
    operator_test_reason: str | None = None,
    shared_payto_addresses: Iterable[str] | dict[str, Any] | None = None,
) -> PayerFeatures:
    """Compute behavioral features from a payer's list of settlement dicts."""
    ordered = sorted(settlements, key=lambda x: (int(x["timestamp"]), int(x.get("block_number", 0))))
    n = len(ordered)
    amounts = [float(x["amount_usdc"]) for x in ordered]
    total_vol = round(sum(amounts), 6)
    med_amt = round(_median(amounts), 6)

    rounded_amounts = {round(a, 4) for a in amounts}
    if n <= 1:
        amount_uniformity = 0.0
        amount_cv = 0.0
    else:
        amount_uniformity = round(1.0 - (len(rounded_amounts) - 1) / (n - 1), 4)
        mean_a = sum(amounts) / n
        if mean_a > 0:
            var_a = sum((a - mean_a) ** 2 for a in amounts) / n
            amount_cv = round(math.sqrt(var_a) / mean_a, 4)
        else:
            amount_cv = 0.0

    pay_to_counts: dict[str, int] = {}
    fac_counts: dict[str, int] = {}
    utc_hour_counts: dict[int, int] = {}
    utc_days: set[str] = set()
    timestamps: list[int] = []

    if shared_payto_addresses is None:
        shared_set: set[str] = set()
    elif isinstance(shared_payto_addresses, dict):
        shared_set = {str(k).lower() for k in shared_payto_addresses.keys()}
    else:
        shared_set = {str(a).lower() for a in shared_payto_addresses}

    shared_spend = 0.0
    shared_tx_count = 0
    for s in ordered:
        pt = str(s["pay_to"]).lower()
        pay_to_counts[pt] = pay_to_counts.get(pt, 0) + 1
        if pt in shared_set:
            shared_spend += float(s["amount_usdc"])
            shared_tx_count += 1
        fc = str(s.get("facilitator") or "Unknown")
        fac_counts[fc] = fac_counts.get(fc, 0) + 1
        ts = int(s["timestamp"])
        timestamps.append(ts)
        dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
        utc_hour_counts[dt_utc.hour] = utc_hour_counts.get(dt_utc.hour, 0) + 1
        utc_days.add(dt_utc.date().isoformat())

    if total_vol > 0:
        shared_payto_spend_share = round(shared_spend / total_vol, 4)
    elif n > 0:
        shared_payto_spend_share = round(shared_tx_count / n, 4)
    else:
        shared_payto_spend_share = 0.0

    utc_hours = set(utc_hour_counts.keys())
    hour_concentration = round(max(utc_hour_counts.values()) / n, 4) if n and utc_hour_counts else 0.0

    unique_pay_to = len(pay_to_counts)
    pay_to_diversity = round(unique_pay_to / n, 4) if n else 0.0
    top_pay_to = max(pay_to_counts.items(), key=lambda kv: kv[1])[0] if pay_to_counts else ""
    primary_fac = max(fac_counts.items(), key=lambda kv: kv[1])[0] if fac_counts else "Unknown"

    gaps = [timestamps[i] - timestamps[i - 1] for i in range(1, n) if timestamps[i] >= timestamps[i - 1]]
    median_gap: float | None = None
    gap_cv: float | None = None
    if gaps:
        median_gap = round(_median([float(g) for g in gaps]), 2)
        if len(gaps) >= 2:
            mean_g = sum(gaps) / len(gaps)
            if mean_g > 0:
                var = sum((g - mean_g) ** 2 for g in gaps) / len(gaps)
                gap_cv = round(math.sqrt(var) / mean_g, 4)
            else:
                gap_cv = 0.0

    first_iso = datetime.fromtimestamp(timestamps[0], tz=timezone.utc).isoformat(timespec="seconds")
    last_iso = datetime.fromtimestamp(timestamps[-1], tz=timezone.utc).isoformat(timespec="seconds")

    dep_bursts = count_dependent_call_bursts(ordered)

    return PayerFeatures(
        address=address.lower(),
        wallet_type=classify_wallet_bytecode(wallet_code),
        non_x402_tx_count=int(non_x402_tx_count),
        payments=n,
        usdc_volume=total_vol,
        median_amount_usdc=med_amt,
        amount_uniformity=amount_uniformity,
        amount_cv=amount_cv,
        unique_pay_to=unique_pay_to,
        pay_to_diversity=pay_to_diversity,
        distinct_utc_hours=len(utc_hours),
        distinct_utc_days=len(utc_days),
        hour_concentration=hour_concentration,
        median_gap_sec=median_gap,
        gap_cv=gap_cv,
        first_seen=first_iso,
        last_seen=last_iso,
        primary_facilitator=primary_fac,
        facilitators=sorted(fac_counts.keys()),
        top_pay_to=top_pay_to,
        dependent_call_bursts=dep_bursts,
        operator_test_reason=operator_test_reason,
        shared_payto_spend_share=shared_payto_spend_share,
    )


def classify_payer(
    features: PayerFeatures,
    covered_utc_hours: int = 24,
    operator_test_reason: str | None = None,
) -> ClassifiedPayer:
    """Apply transparent, additive heuristic scoring to classify a payer.

    Operator-test funding traces are checked FIRST (before human, agent, script, and
    insufficient_data). Remaining payers with <= 2 observed payments are classified as
    ``insufficient_data``. The hour-of-day spread threshold scales with ``covered_utc_hours``.
    """
    op_reason = operator_test_reason or features.operator_test_reason
    if op_reason:
        return ClassifiedPayer(
            address=features.address,
            payer_class="operator_test",
            confidence=0.90,
            scores={"operator_test": 1.0, "human": 0.0, "agent": 0.0, "script": 0.0},
            reasons=[op_reason],
            wallet_type=features.wallet_type,
            non_x402_tx_count=features.non_x402_tx_count,
            payments=features.payments,
            usdc_volume=features.usdc_volume,
            median_amount_usdc=features.median_amount_usdc,
            unique_pay_to=features.unique_pay_to,
            distinct_utc_hours=features.distinct_utc_hours,
            first_seen=features.first_seen,
            last_seen=features.last_seen,
            facilitator=features.primary_facilitator,
            facilitators=features.facilitators,
            top_pay_to=features.top_pay_to,
            dependent_call_bursts=features.dependent_call_bursts,
            hour_concentration=features.hour_concentration,
            amount_cv=features.amount_cv,
            gap_cv=features.gap_cv,
        )

    if features.payments < MIN_PAYMENTS_FOR_CLASSIFICATION:
        plural = "payment" if features.payments == 1 else "payments"
        return ClassifiedPayer(
            address=features.address,
            payer_class="insufficient_data",
            confidence=0.0,
            scores={"human": 0.0, "agent": 0.0, "script": 0.0},
            reasons=[
                f"Insufficient sample ({features.payments} {plural} <= 2; minimum {MIN_PAYMENTS_FOR_CLASSIFICATION} required)"
            ],
            wallet_type=features.wallet_type,
            non_x402_tx_count=features.non_x402_tx_count,
            payments=features.payments,
            usdc_volume=features.usdc_volume,
            median_amount_usdc=features.median_amount_usdc,
            unique_pay_to=features.unique_pay_to,
            distinct_utc_hours=features.distinct_utc_hours,
            first_seen=features.first_seen,
            last_seen=features.last_seen,
            facilitator=features.primary_facilitator,
            facilitators=features.facilitators,
            top_pay_to=features.top_pay_to,
            dependent_call_bursts=features.dependent_call_bursts,
            hour_concentration=features.hour_concentration,
            amount_cv=features.amount_cv,
            gap_cv=features.gap_cv,
        )

    scores = {"human": 1.0, "agent": 1.0, "script": 1.0}
    reasons: list[str] = []

    # 1. Wallet type (bytecode)
    if features.wallet_type == "smart_wallet":
        scores["human"] += 1.4
        scores["agent"] += 0.9
        reasons.append("Smart-contract wallet bytecode")
    elif features.wallet_type == "eip7702":
        scores["human"] += 0.8
        scores["agent"] += 1.1
        reasons.append("EIP-7702 delegated EOA")
    else:
        scores["script"] += 0.6
        scores["agent"] += 0.6

    # 2. Non-x402 onchain activity (Base nonce)
    if features.non_x402_tx_count >= 25:
        scores["human"] += 2.6
        reasons.append(f"High non-x402 Base activity (nonce {features.non_x402_tx_count})")
    elif features.non_x402_tx_count >= 5:
        scores["human"] += 1.3
        scores["agent"] += 0.5
        reasons.append(f"Moderate non-x402 Base activity (nonce {features.non_x402_tx_count})")
    elif features.non_x402_tx_count == 0 and features.payments >= 3:
        scores["script"] += 1.5
        scores["agent"] += 1.4
        reasons.append("Zero non-x402 Base nonce (dedicated x402 wallet)")
    elif features.non_x402_tx_count <= 2 and features.payments >= 2:
        scores["agent"] += 1.0
        scores["script"] += 0.8
        reasons.append(f"Minimal non-x402 activity (nonce {features.non_x402_tx_count})")

    # 3. Payment volume / repetition & cadence regularity
    if features.payments >= 8 and features.gap_cv is not None and features.gap_cv <= 0.45:
        scores["script"] += 3.0
        reasons.append(f"Mechanical cadence (gap CV={features.gap_cv:.2f} over {features.payments} txs)")
    elif features.payments >= 4 and features.median_gap_sec is not None and features.median_gap_sec <= 90:
        scores["script"] += 2.4
        reasons.append(f"Rapid automated burst (median gap {features.median_gap_sec:.0f}s)")
    elif features.payments >= 4 and features.median_gap_sec is not None and features.median_gap_sec <= 600:
        scores["agent"] += 1.6
        scores["script"] += 0.9
        reasons.append(f"Task-paced cadence (median gap {features.median_gap_sec:.0f}s)")

    # 4. Amount uniformity & micropayment profile
    if features.payments >= 4 and features.amount_uniformity >= 0.85:
        if features.median_amount_usdc <= 0.05:
            scores["script"] += 2.2
            reasons.append(
                f"Uniform micropayments (uniformity={features.amount_uniformity:.2f}, median=${features.median_amount_usdc:.4f})"
            )
        else:
            scores["script"] += 1.2
            scores["agent"] += 0.9
            reasons.append(f"Repeated fixed amount (uniformity={features.amount_uniformity:.2f})")
    elif features.payments >= 3 and features.amount_uniformity < 0.75:
        scores["agent"] += 1.5
        scores["human"] += 0.5
        reasons.append(f"Varied payment amounts (uniformity={features.amount_uniformity:.2f})")

    if features.median_amount_usdc >= 1.0:
        scores["human"] += 1.3
        reasons.append(f"Higher ticket size (median ${features.median_amount_usdc:.2f})")
    elif features.median_amount_usdc <= 0.01 and features.payments >= 3:
        scores["script"] += 1.0
        scores["agent"] += 0.7

    # 5. Counterparty (payTo) diversity (distinct payTo count is a lower bound for shared addresses)
    mostly_shared_payto = features.shared_payto_spend_share > SHARED_PAYTO_SPEND_THRESHOLD
    if features.unique_pay_to >= 3:
        scores["agent"] += 2.4
        reasons.append(f"Multi-endpoint API consumer ({features.unique_pay_to} unique payTo)")
    elif features.unique_pay_to == 2 and features.payments >= 3:
        scores["agent"] += 1.2
        reasons.append("Pays across 2 distinct endpoints")
    elif features.unique_pay_to == 1 and features.payments >= 6:
        if mostly_shared_payto:
            reasons.append(
                f"Shared multi-agent payTo ({features.shared_payto_spend_share:.0%} spend; low payTo count neutralized)"
            )
        else:
            scores["script"] += 2.1
            reasons.append(f"Single-endpoint loop ({features.payments} txs to 1 payTo)")

    # 6. Sample-scaled UTC hour-of-day spread
    covered_hours = max(1, min(24, int(covered_utc_hours)))
    high_hour_thresh = hour_spread_threshold(covered_hours)
    mod_hour_thresh = min(covered_hours, max(3, math.ceil(HOUR_SPREAD_MOD_FRACTION * covered_hours)))
    low_hour_thresh = max(2, math.floor(HOUR_SPREAD_LOW_FRACTION * covered_hours))
    hour_ratio = min(1.0, features.distinct_utc_hours / covered_hours)

    if features.distinct_utc_hours >= high_hour_thresh and features.payments >= HOUR_SPREAD_MIN_PAYMENTS:
        scores["script"] += 1.6
        scores["agent"] += 1.2
        reasons.append(
            f"24/7 operation ({features.distinct_utc_hours}/{covered_hours} sampled UTC hours, {hour_ratio:.0%})"
        )
    elif features.distinct_utc_hours >= mod_hour_thresh and features.payments >= 10:
        scores["agent"] += 0.9
        scores["script"] += 0.7
    elif features.distinct_utc_hours <= low_hour_thresh and features.payments <= 5:
        scores["human"] += 0.6

    # 7. Dependent-call proxy + timing/amount/payTo variance (cron vs adaptive agent)
    if features.dependent_call_bursts >= 2:
        scores["agent"] += 2.0
        reasons.append(f"Dependent-call proxy ({features.dependent_call_bursts} search-then-detail bursts)")
    elif features.dependent_call_bursts == 1:
        scores["agent"] += 1.4
        reasons.append("Dependent-call proxy (1 search-then-detail burst)")

    has_regular_timing = (
        (features.gap_cv is not None and features.gap_cv <= 0.45 and features.payments >= 4)
        or (features.hour_concentration >= 0.70 and features.distinct_utc_days >= 2 and features.payments >= 3)
    )
    if has_regular_timing and features.amount_cv <= 0.05 and features.unique_pay_to == 1 and not mostly_shared_payto:
        scores["script"] += 1.6
        if features.hour_concentration >= 0.70 and features.distinct_utc_days >= 2:
            reasons.append(
                f"Cron-like hour concentration ({features.hour_concentration:.0%} in 1 UTC hour across "
                f"{features.distinct_utc_days}d, amount CV={features.amount_cv:.2f})"
            )
        else:
            reasons.append(
                f"Regular fixed-amount single-payTo cadence (gap CV={features.gap_cv:.2f}, amount CV={features.amount_cv:.2f})"
            )
    elif (
        features.amount_cv >= 0.25
        and (
            features.dependent_call_bursts >= 1
            or (features.unique_pay_to >= 2 and features.non_x402_tx_count < 25 and features.median_amount_usdc < 1.0)
        )
    ):
        scores["agent"] += 1.5
        reasons.append(
            f"Varied amounts & endpoint/dependent calls (amount CV={features.amount_cv:.2f}, {features.unique_pay_to} payTo)"
        )

    # Determine winning class & calibrated heuristic confidence
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    winner, top_score = ranked[0]
    runner_up = ranked[1][1]
    total_score = sum(scores.values())

    margin = (top_score - runner_up) / max(top_score, 1e-6)
    share = top_score / max(total_score, 1e-6)
    sample_factor = min(1.0, 0.55 + 0.09 * min(features.payments, 5))
    raw_conf = (0.35 + 0.55 * margin + 0.15 * share) * sample_factor
    confidence = round(max(0.35, min(0.95, raw_conf)), 2)

    return ClassifiedPayer(
        address=features.address,
        payer_class=winner,
        confidence=confidence,
        scores={k: round(v, 2) for k, v in scores.items()},
        reasons=reasons[:6],
        wallet_type=features.wallet_type,
        non_x402_tx_count=features.non_x402_tx_count,
        payments=features.payments,
        usdc_volume=features.usdc_volume,
        median_amount_usdc=features.median_amount_usdc,
        unique_pay_to=features.unique_pay_to,
        distinct_utc_hours=features.distinct_utc_hours,
        first_seen=features.first_seen,
        last_seen=features.last_seen,
        facilitator=features.primary_facilitator,
        facilitators=features.facilitators,
        top_pay_to=features.top_pay_to,
        dependent_call_bursts=features.dependent_call_bursts,
        hour_concentration=features.hour_concentration,
        amount_cv=features.amount_cv,
        gap_cv=features.gap_cv,
    )
