"""Unit tests verifying Base 200 ms block-timestamp resolution without fixed block times."""
from __future__ import annotations

from typing import Any

from x402_payer_signals.log_parser import TOPIC_AUTHORIZATION_USED, parse_authorization_used_log
from x402_payer_signals.rpc import BlockTimeIndex


class SyntheticUpgradeRpc:
    """Mock Base RPC simulating 2 s blocks before upgrade_block and 200 ms blocks after."""

    def __init__(self, genesis_ts: int, upgrade_block: int, latest_block: int):
        self.genesis_ts = int(genesis_ts)
        self.upgrade_block = int(upgrade_block)
        self.latest_block = int(latest_block)
        self.upgrade_ts = self.genesis_ts + int((self.upgrade_block - 1) * 2.0)
        self.calls: list[tuple[str, list[Any]]] = []

    def ts_for_block(self, bn: int) -> int:
        if bn <= self.upgrade_block:
            return self.genesis_ts + int((bn - 1) * 2.0)
        return self.upgrade_ts + int((bn - self.upgrade_block) * 0.2)

    def single(self, method: str, params: list[Any]) -> Any:
        self.calls.append((method, params))
        if method == "eth_getBlockByNumber":
            tag = params[0]
            bn = self.latest_block if tag == "latest" else int(tag, 16)
            bn = max(1, min(self.latest_block, bn))
            return {"number": hex(bn), "timestamp": hex(self.ts_for_block(bn))}
        raise NotImplementedError(method)

    def batch(self, calls: list[tuple[str, list[Any]]], chunk_size: int = 40) -> list[Any]:
        return [self.single(m, p) for m, p in calls]


def test_parse_log_extracts_block_timestamp():
    payer = "0x1111111111111111111111111111111111111111"
    nonce = "0x" + "ab" * 32
    ts = 1796530336
    log = {
        "topics": [TOPIC_AUTHORIZATION_USED, "0x" + "0" * 24 + payer[2:], nonce],
        "blockNumber": hex(66_700_000),
        "blockTimestamp": hex(ts),
        "transactionHash": "0x" + "cc" * 32,
    }
    parsed = parse_authorization_used_log(log)
    assert parsed is not None
    assert parsed["block_timestamp"] == ts


def test_block_time_index_finds_exact_200ms_and_upgrade_blocks():
    # Upgrade at block 1000: 2s before, 200ms after
    rpc = SyntheticUpgradeRpc(genesis_ts=1780000000, upgrade_block=1000, latest_block=50000)
    bidx = BlockTimeIndex(rpc, latest_block=50000, latest_ts=rpc.ts_for_block(50000))

    # 100 seconds before tip at 200ms/block is 500 blocks (NOT 50 blocks)
    target_ts = rpc.ts_for_block(50000) - 100
    found = bidx.find_block_at_timestamp(target_ts, tolerance_sec=1)
    assert abs(rpc.ts_for_block(found) - target_ts) <= 1
    assert 49490 <= found <= 49510
