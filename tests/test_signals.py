"""Unit tests for all 7 x402-payer-signals pure functions and combined scoring."""
from __future__ import annotations

import pytest

from x402_payer_signals import (
    KNOWN_FUNDER_TAGS,
    classify_payer,
    compute_top_n_payer_shares,
    compute_top_payer_stats,
    detect_cadence_regularity,
    detect_circular_flow,
    detect_common_funder,
    detect_funder_confound,
    detect_identical_amounts,
    detect_payer_concentration,
    detect_wallet_age,
    evaluate_operator_test,
    extract_payer_features,
    is_near_constant_cadence,
    overall_payer_concentration,
    score_settlements,
)

PAY_TO = "0x" + "a" * 40
BASE_TS = 1_795_000_000


def _make_settlements(
    payer: str,
    gaps: list[int],
    pay_to: str = PAY_TO,
    amount: float = 0.01,
) -> list[dict]:
    ts = BASE_TS
    out = []
    for i, g in enumerate([0] + list(gaps)):
        ts += g
        out.append({
            "tx_hash": f"0x{payer[-4:]}{i:060d}",
            "block_number": 66_700_000 + i,
            "timestamp": ts,
            "payer": payer,
            "pay_to": pay_to,
            "amount_usdc": amount,
            "facilitator": "Coinbase CDP",
            "method": "transferWithAuthorization",
        })
    return out


class TestCadenceRegularity:
    def test_near_constant_cadence_cv_below_one_percent(self):
        # ~300s intervals with 1s jitter every 10th payment -> CV < 0.01
        gaps = [301 if i % 10 == 0 else 300 for i in range(40)]
        ts = BASE_TS
        timestamps = [ts]
        for g in gaps:
            ts += g
            timestamps.append(ts)

        sig = detect_cadence_regularity(timestamps)
        assert sig.fired is True
        assert sig.near_constant_cadence is True
        assert sig.mechanical_cadence is True
        assert sig.gap_cv is not None
        assert sig.gap_cv < 0.01

        payer = "0x" + "1" * 40
        feats = extract_payer_features(payer, _make_settlements(payer, gaps))
        cp = classify_payer(feats).to_dict()
        assert is_near_constant_cadence(cp) is True

    def test_bursty_cadence_not_flagged(self):
        gaps = [5, 400, 12, 3600, 60, 9, 2000, 30, 700, 15]
        ts = BASE_TS
        timestamps = [ts]
        for g in gaps:
            ts += g
            timestamps.append(ts)

        sig = detect_cadence_regularity(timestamps)
        assert sig.fired is False
        assert sig.near_constant_cadence is False
        assert sig.gap_cv is not None and sig.gap_cv > 0.5

    def test_too_few_payments_not_near_constant(self):
        assert is_near_constant_cadence({"gap_cv": 0.0, "payments": 7}) is False
        assert is_near_constant_cadence({"gap_cv": None, "payments": 50}) is False
        assert is_near_constant_cadence({"gap_cv": 0.005, "payments": 8}) is True


class TestCircularFlow:
    def test_circular_a_to_b_to_a_detected(self):
        a = "0x" + "1" * 40
        b = "0x" + "2" * 40
        c = "0x" + "3" * 40
        transfers = [
            {"from": a, "to": b, "amount_usdc": 1.0, "timestamp": BASE_TS},
            {"from": b, "to": a, "amount_usdc": 1.0, "timestamp": BASE_TS + 10},
            {"from": a, "to": c, "amount_usdc": 0.5, "timestamp": BASE_TS + 20},
        ]
        sig = detect_circular_flow(transfers)
        assert sig.fired is True
        assert [a, b, a] in sig.cycles
        assert sig.cycle_edges == 2
        assert a in sig.involved_addresses and b in sig.involved_addresses

    def test_dag_flow_not_flagged(self):
        a = "0x" + "1" * 40
        b = "0x" + "2" * 40
        c = "0x" + "3" * 40
        transfers = [
            {"payer": a, "pay_to": b, "amount_usdc": 0.05, "timestamp": BASE_TS},
            {"payer": b, "pay_to": c, "amount_usdc": 0.05, "timestamp": BASE_TS + 5},
        ]
        sig = detect_circular_flow(transfers)
        assert sig.fired is False
        assert sig.cycles == []


class TestIdenticalAmounts:
    def test_identical_amounts_detected(self):
        sig = detect_identical_amounts([0.01, 0.01, 0.01, 0.01, 0.01])
        assert sig.fired is True
        assert sig.unique_amounts == 1
        assert sig.amount_uniformity == 1.0
        assert sig.amount_cv == 0.0

    def test_varied_amounts_not_flagged(self):
        sig = detect_identical_amounts([0.01, 0.25, 1.50, 0.03, 0.80])
        assert sig.fired is False
        assert sig.unique_amounts == 5
        assert sig.amount_uniformity == 0.0


class TestPayerConcentration:
    COUNTS = {
        "0xa": 50, "0xb": 20, "0xc": 10, "0xd": 5, "0xe": 5,
        "0xf": 4, "0x1": 2, "0x2": 1, "0x3": 1, "0x4": 1, "0x5": 1,
    }

    def test_concentration_uses_same_denominator_as_top_payer_share(self):
        total = sum(self.COUNTS.values())  # 100
        _, _, top1 = compute_top_payer_stats(self.COUNTS, total)
        shares = compute_top_n_payer_shares(self.COUNTS, total)
        assert top1 == 0.5
        assert shares == {"top3_payer_share": 0.8, "top10_payer_share": 0.99}
        assert top1 <= shares["top3_payer_share"] <= shares["top10_payer_share"] <= 1.0

        sig = detect_payer_concentration(self.COUNTS, total)
        assert sig.fired is True
        assert sig.top_payer_share == 0.5
        assert sig.top3_payer_share == 0.8
        assert sig.top10_payer_share == 0.99

    def test_empty_concentration(self):
        assert compute_top_n_payer_shares({}, 0) == {"top3_payer_share": 0.0, "top10_payer_share": 0.0}
        sig = detect_payer_concentration({}, 0)
        assert sig.fired is False
        assert sig.top_payer_share == 0.0

    def test_overall_payer_concentration_matches(self):
        settlements = []
        for payer, count in self.COUNTS.items():
            for i in range(count):
                settlements.append({
                    "pay_to": PAY_TO,
                    "payer": payer,
                    "amount_usdc": 0.01,
                    "timestamp": BASE_TS + i,
                })
        overall = overall_payer_concentration(settlements)
        assert overall["basis"] == "settlements"
        assert overall["top_payer_share"] == 0.5
        assert overall["top3_payer_share"] == 0.8
        assert overall["top10_payer_share"] == 0.99


class TestCommonFunderAndConfound:
    EXCHANGE = "0x05e3a758fdd29d28435019ac453297ea37b61b62"
    FACILITATOR = "0x8f5cb67b49555e614892b7233cfddebfb746e531"
    PRIVATE = "0x" + "9" * 40

    def test_custodial_common_funder_must_not_count_as_wash_or_operator_test(self):
        payers = {f"0x{i:040x}": {self.EXCHANGE} for i in range(1, 6)}
        confound_sig = detect_funder_confound(payers)
        assert confound_sig.fired is True
        assert confound_sig.is_confound_only is True
        assert confound_sig.confounded_count == 5

        # When a caller explicitly excludes the tagged funders, they produce no cluster or match.
        # score_settlements does not do this by default: there a tagged exchange stays common-funder
        # evidence and the confound is an annotation only (see test_funding_lookup).
        common_sig = detect_common_funder(
            payer_funders=payers,
            paid_pay_tos_by_payer={p: {PAY_TO} for p in payers},
            pay_to_funders_map={PAY_TO: {self.EXCHANGE}},
            excluded_funders=set(KNOWN_FUNDER_TAGS),
        )
        assert common_sig.fired is False
        assert common_sig.operator_test_matches == {}

    def test_custodial_confound_never_forces_wash_or_script_verdict(self):
        # A human-like payer (high nonce, varied amounts, multiple payTos) funded by an exchange
        # must remain organic/human even when funder_confound fires.
        payer = "0x" + "4" * 40
        settlements = [
            {"tx_hash": f"0x{i:064x}", "block_number": 100 + i, "timestamp": BASE_TS + i * 3700,
             "payer": payer, "pay_to": f"0x{chr(ord('a') + i) * 40}", "amount_usdc": 1.25 + i * 0.5,
             "facilitator": "Coinbase CDP"}
            for i in range(4)
        ]
        result = score_settlements(
            settlements,
            payer_funders={payer: {self.EXCHANGE}, "0x" + "5" * 40: {self.EXCHANGE}},
            non_x402_nonces={payer: 40},
        )
        assert result.payer_counts["human"] == 1
        assert result.payer_counts["script"] == 0
        assert result.estimated_organic_share == 1.0
        assert payer in result.funder_confounds
        assert result.funder_confounds[payer]["kind"] == "exchange"

    def test_private_shared_funder_is_common_funder_and_operator_evidence(self):
        p1 = "0x" + "5" * 40
        p2 = "0x" + "6" * 40
        m = evaluate_operator_test(
            p1,
            {PAY_TO},
            {self.PRIVATE},
            {PAY_TO: {self.PRIVATE}},
            {PAY_TO: set()},
            excluded_funders=set(KNOWN_FUNDER_TAGS),
        )
        assert m is not None
        assert m.rule == "shared_funder"

        sig = detect_common_funder(
            payer_funders={p1: {self.PRIVATE}, p2: {self.PRIVATE}},
            paid_pay_tos_by_payer={p1: {PAY_TO}, p2: {PAY_TO}},
            pay_to_funders_map={PAY_TO: {self.PRIVATE}},
        )
        assert sig.fired is True
        assert self.PRIVATE in sig.shared_funder_clusters


class TestWalletAge:
    def test_young_wallet_fires(self):
        sig = detect_wallet_age(first_seen_ts=BASE_TS - 2 * 86400, reference_ts=BASE_TS, young_threshold_days=7.0)
        assert sig.fired is True
        assert sig.is_young_wallet is True
        assert sig.age_days == 2.0

    def test_established_wallet_does_not_fire(self):
        sig = detect_wallet_age(first_seen_ts=BASE_TS - 30 * 86400, reference_ts=BASE_TS, young_threshold_days=7.0)
        assert sig.fired is False
        assert sig.is_young_wallet is False
        assert sig.age_days == 30.0

    def test_unknown_age_returns_none(self):
        sig = detect_wallet_age(first_seen_ts=None, reference_ts=BASE_TS)
        assert sig.fired is False
        assert sig.is_young_wallet is None


class TestCombinedScore:
    def test_combined_score_worded_as_estimate_never_proof(self):
        p_script = "0x" + "1" * 40
        settlements = _make_settlements(p_script, [300] * 10, amount=0.01)
        res = score_settlements(settlements)
        assert res.estimated_organic_share == 0.0
        assert "Estimated organic share" in res.summary
        assert "not proof" in res.disclaimer.lower()
        assert "cadence_regularity" in res.signals_fired
        assert "identical_amounts" in res.signals_fired


class TestReviewFixes:
    def test_identical_amounts_matches_classifier_rule(self):
        # Classifier: payments >= 4 and uniformity >= 0.85; three identical payments are not enough.
        assert detect_identical_amounts([0.01, 0.01, 0.01]).fired is False
        assert detect_identical_amounts([0.01] * 4).fired is True

    def test_duplicate_settlement_rows_are_counted_once(self):
        p = "0x" + "2" * 40
        rows = _make_settlements(p, [300] * 4)
        res = score_settlements(rows + rows[:2])
        assert res.total_settlements == 5

    def test_bundled_shared_payto_registry_is_used(self):
        from x402_payer_signals import shared_payto_addresses

        shared = next(iter(shared_payto_addresses()))
        p = "0x" + "3" * 40
        rows = _make_settlements(p, [7200, 300, 9000, 60, 4000, 800], pay_to=shared, amount=0.02)
        reasons_default = classify_payer(extract_payer_features(p, rows, shared_payto_addresses=[shared])).reasons
        assert any("Shared multi-agent payTo" in r for r in reasons_default)
