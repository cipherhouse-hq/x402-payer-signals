"""End-to-end tests for fetch -> funding lookup -> score on a simulated Base chain (mocked RPC)."""
from __future__ import annotations

import json
import re

import pytest
from fakechain import ZERO, FakeChain

from x402_payer_signals import (
    fetch_seller_window,
    find_first_funding,
    lookup_funding,
    score_settlements,
    score_settlements_with_funding,
)
from x402_payer_signals.cli import main
from x402_payer_signals.funding_lookup import FirstFundingCache

ADDR_RE = re.compile(r"0x[0-9a-f]{40}")

FACILITATOR = "0xdbdf3d8ed80f84c35d01c6c9f9271761bad90ba6"  # Coinbase CDP, in the bundled registry
EXCHANGE = "0x05e3a758fdd29d28435019ac453297ea37b61b62"  # tagged "exchange" in KNOWN_FUNDER_TAGS


def a(n: int) -> str:
    return "0x" + f"{n:040x}"


SELLER = a(0x5E11E7)
PRIVATE_FUNDER = a(0xF1)
ROUTER = a(0xF2)
OUTSIDER = a(0xF3)
ROGUE_SUBMITTER = a(0xF4)
A, B, C, D, E, F, G, H = (a(0xA0 + i) for i in range(8))


def build_chain() -> FakeChain:
    ch = FakeChain()
    ch.usdc(1_000, ZERO, SELLER, 10)  # seller existed long before the lookback
    ch.usdc(10, ZERO, ROUTER, 100)
    ch.eth(5, OUTSIDER, H)  # H: active before the lookback start
    ch.usdc(6, ZERO, H, 5)
    # A and B share a private funder (common funder, not a confound)
    ch.usdc(50_000, PRIVATE_FUNDER, A, 5)
    ch.usdc(50_500, PRIVATE_FUNDER, B, 5)
    # C is funded by the seller inside the window: operator test + circular flow, and a young wallet
    ch.usdc(459_000, SELLER, C, 5)
    # D and E (older than 7 days): first funded with ETH by a tagged exchange, then USDC from a mint
    ch.eth(25_000, EXCHANGE, D)
    ch.usdc(25_010, ZERO, D, 5)
    ch.eth(25_100, EXCHANGE, E)
    ch.usdc(25_110, ZERO, E, 5)
    # F and G share a high-fan-out router (> 500 recipients in the window)
    ch.usdc(100_000, ROUTER, F, 5)
    ch.usdc(100_100, ROUTER, G, 5)
    for i in range(501):
        ch.usdc(470_000 + i, ROUTER, a(0x100000 + i), 0.01)
    # x402 settlements: 4 per payer, submitted by a registered facilitator
    for idx, p in enumerate((A, B, C, D, E, F, G, H)):
        for i in range(4):
            ch.usdc(460_000 + i * 5_000 + idx * 10, p, SELLER, 0.01 + 0.001 * i, submitter=FACILITATOR, eip3009=True)
    # Not x402: EIP-3009 from a submitter outside the registry, and a plain transfer to the seller
    ch.usdc(480_000, A, SELLER, 0.02, submitter=ROGUE_SUBMITTER, eip3009=True)
    ch.usdc(481_000, OUTSIDER, SELLER, 1.0)
    return ch


@pytest.fixture(scope="module")
def chain() -> FakeChain:
    return build_chain()


@pytest.fixture(scope="module")
def fetched(chain):
    return fetch_seller_window(SELLER, days=0.1, rpc=chain)


@pytest.fixture(scope="module")
def report(chain, fetched, tmp_path_factory):
    cache = tmp_path_factory.mktemp("cache") / "first_funding.json"
    return lookup_funding(fetched, chain, chain, lookback_days=9, cache_path=cache, quiet=True)


def test_fetch_keeps_only_registered_facilitator_eip3009(fetched):
    assert len(fetched.settlements) == 32
    assert {s.facilitator for s in fetched.settlements} == {"Coinbase CDP"}
    assert fetched.unmatched_eip3009_txs == 1
    assert fetched.non_x402_incoming_senders == {OUTSIDER}  # rogue-submitted EIP-3009 is neither
    assert fetched.missing_receipts == 0


def test_missing_receipt_is_dropped_and_counted_not_misfiled():
    class FlakyChain(FakeChain):
        def _receipt(self, txh):  # one settlement's receipt never comes back
            return None if txh == self.flaky else super()._receipt(txh)

    ch = FlakyChain()
    ch.usdc(100, ZERO, A, 5)
    evs = [ch.usdc(470_000 + i, A, SELLER, 0.01, submitter=FACILITATOR, eip3009=True) for i in range(3)]
    ch.flaky = evs[1].tx_hash
    got = fetch_seller_window(SELLER, days=0.1, rpc=ch)
    assert len(got.settlements) == 2
    assert got.missing_receipts == 1
    assert not got.non_x402_incoming_senders


def test_first_funding_found_at_exact_block_with_block_timestamp(chain, report):
    pa = report["payers"][A]
    assert pa["first_active_block"] == 50_000
    assert pa["first_active_ts"] == chain.ts(50_000)
    assert pa["first_funder"] == PRIVATE_FUNDER
    assert pa["first_funding_asset"] == "USDC"
    pd = report["payers"][D]
    assert pd["first_funder"] == EXCHANGE
    assert pd["first_funding_asset"] == "ETH"
    assert report["payers"][H]["older_than_lookback"] is True
    assert report["payers"][H]["first_funder"] is None


def test_high_fan_out_funder_is_custodial(report):
    from x402_payer_signals.funding_lookup import high_fan_out_funders

    flagged = high_fan_out_funders(report["funders"])
    assert ROUTER in flagged and "recipients" in flagged[ROUTER]
    assert PRIVATE_FUNDER not in flagged
    assert report["funders"][ROUTER]["window_usdc_recipients"] == 501
    assert C in report["pay_to_funded"][SELLER]
    assert OUTSIDER in report["pay_to_funders"][SELLER]


def test_all_seven_signals_live_from_funding_report(fetched, report):
    res = score_settlements_with_funding(fetched.settlements, report, covered_utc_hours=3)
    det = res.signal_details
    # The tagged exchange stays a common funder (annotated as a confound); the router is removed
    # by the classifier's baseline fan-out filter; USDC mints (zero address) never count.
    assert det["common_funder"]["shared_funder_clusters"] == {EXCHANGE: [D, E], PRIVATE_FUNDER: [A, B]}
    assert list(det["common_funder"]["operator_test_matches"]) == [C]
    assert det["common_funder"]["operator_test_matches"][C]["rule"] == "direct_payto_funder"
    assert det["circular_flow"]["fired"] and {C, SELLER} <= set(det["circular_flow"]["involved_addresses"])
    assert det["wallet_age"]["young_wallets"] == [C]
    assert det["wallet_age"]["older_than_lookback"] == 1
    kinds = {p: v["kind"] for p, v in res.funder_confounds.items()}
    assert kinds == {D: "exchange", E: "exchange", F: "custodial_or_router", G: "custodial_or_router"}
    assert res.payer_counts["operator_test"] == 1
    for name in ("common_funder", "circular_flow", "wallet_age", "funder_confound_annotation"):
        assert name in res.signals_fired


def test_confound_annotation_never_changes_a_class_or_verdict(fetched, report):
    on = score_settlements_with_funding(fetched.settlements, report, covered_utc_hours=3)
    off = score_settlements_with_funding(fetched.settlements, report, covered_utc_hours=3, annotate_confounds=False)
    assert on.funder_confounds and not off.funder_confounds
    assert on.payer_classes == off.payer_classes
    assert on.signal_details["common_funder"] == off.signal_details["common_funder"]


def test_tagged_exchange_shared_with_seller_still_gives_operator_test():
    """Regression for the classifier's 672cf09: a tagged exchange that funded both the payTo and the
    payer must keep the shared_funder operator-test verdict; the confound is only an annotation."""
    p1, p2 = a(0xB1), a(0xB2)
    rows = [
        {"tx_hash": f"0x{i:064x}", "block_number": 100 + i, "timestamp": 1_797_000_000 + i * 600,
         "payer": p, "pay_to": SELLER, "amount_usdc": 0.01 + 0.002 * i}
        for i, p in enumerate([p1, p1, p1, p2, p2, p2])
    ]
    kw = dict(payer_funders={p1: {EXCHANGE}, p2: {EXCHANGE}}, pay_to_funders_map={SELLER: {EXCHANGE}})
    on = score_settlements(rows, **kw)
    off = score_settlements(rows, annotate_confounds=False, **kw)
    assert on.payer_classes == off.payer_classes == {p1: "operator_test", p2: "operator_test"}
    assert {v["kind"] for v in on.funder_confounds.values()} == {"exchange"}


def test_first_funding_cache_skips_archive_calls(chain, tmp_path):
    cache_path = tmp_path / "ff.json"
    first = {A: 460_000, H: 460_070}
    find_first_funding(chain, first, 21_200, cache=FirstFundingCache(cache_path))
    before = len(chain.calls)
    again = find_first_funding(chain, first, 21_200, cache=FirstFundingCache(cache_path))
    assert len(chain.calls) == before
    assert again[A].first_active_block == 50_000
    assert again[H].older_than_lookback


def test_aggregate_output_has_no_addresses(fetched, report, tmp_path, capsys):
    res = score_settlements_with_funding(fetched.settlements, report)
    assert not ADDR_RE.search(json.dumps(res.to_aggregate_dict()))

    st = tmp_path / "s.jsonl"
    st.write_text("\n".join(json.dumps(s.__dict__) for s in fetched.settlements), encoding="utf-8")
    fr = tmp_path / "f.json"
    fr.write_text(json.dumps(report), encoding="utf-8")
    assert main(["score", str(st), "--funding", str(fr), "--aggregate"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["signals"]["wallet_age"]["young_wallets"] == 1
    assert not ADDR_RE.search(out)
    assert main(["score", str(st), "--funding", str(fr)]) == 0
    assert not ADDR_RE.search(capsys.readouterr().out)


def test_funder_linked_to_seller_with_extra_wallets_outside_sample_stays_operator_evidence():
    """Classifier PR #2 rule: wallets a funder paid outside the sample are unknown, not unrelated.

    A funder that also funded the seller and two sampled payers, plus 25 wallets that never paid
    the seller, must not be dropped as a > 20 unrelated fan-out faucet.
    """
    ch = FakeChain()
    op = a(0xF7)
    ch.usdc(10, ZERO, op, 100)
    ch.usdc(458_000, op, SELLER, 1.0)  # funds the payTo (non-x402): links op to the seller
    p1, p2 = a(0xC1), a(0xC2)
    ch.usdc(458_100, op, p1, 5)
    ch.usdc(458_200, op, p2, 5)
    for i in range(25):
        ch.usdc(465_000 + i, op, a(0x200000 + i), 0.5)
    for idx, p in enumerate((p1, p2)):
        for i in range(3):
            ch.usdc(470_000 + i * 900 + idx * 7, p, SELLER, 0.01 + 0.003 * i, submitter=FACILITATOR, eip3009=True)
    got = fetch_seller_window(SELLER, days=0.1, rpc=ch)
    rep = lookup_funding(got, ch, ch, lookback_days=9, quiet=True)
    from x402_payer_signals.funding_lookup import high_fan_out_funders

    assert rep["funders"][op]["window_usdc_recipients"] == 28
    assert rep["funders"][op]["unrelated_funded"] == 0
    assert op not in high_fan_out_funders(rep["funders"])
    res = score_settlements_with_funding(got.settlements, rep)
    assert res.signal_details["common_funder"]["shared_funder_clusters"] == {op: [p1, p2]}
    assert {v["rule"] for v in res.signal_details["common_funder"]["operator_test_matches"].values()} == {"shared_funder"}
    assert res.payer_classes == {p1: "operator_test", p2: "operator_test"}


def test_unrelated_funded_payers_ignores_wallets_outside_sample():
    from x402_payer_signals import unrelated_funded_payers

    assert unrelated_funded_payers({"a", "b", "x"}, linked_payers={"a"}, sample_payers={"a", "b"}) == {"b"}
