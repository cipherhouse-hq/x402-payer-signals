"""In-memory Base chain for tests: answers the JSON-RPC calls the package makes.

Blocks are 2 s apart up to ``upgrade_block`` and 200 ms apart after it, like Base before and after
2026-11-05. Value moves are recorded as events; state calls (nonce, ETH balance, USDC balanceOf)
are answered at any historical block, like an archive node.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from x402_payer_signals.log_parser import TOPIC_AUTHORIZATION_USED, TOPIC_TRANSFER, USDC_BASE

ZERO = "0x" + "0" * 40


def pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower().removeprefix("0x")


@dataclass
class Event:
    block: int
    kind: str  # "eth" (native transfer tx), "usdc" (Transfer log), "tx" (plain tx from sender)
    frm: str
    to: str
    value: int
    tx_hash: str
    tx_index: int = 0
    submitter: str | None = None  # tx.from for usdc events (facilitator for x402 settlements)
    eip3009: bool = False


class FakeChain:
    def __init__(self, genesis_ts: int = 1_790_000_000, upgrade_block: int = 400_000, latest_block: int = 500_000):
        self.genesis_ts = genesis_ts
        self.upgrade_block = upgrade_block
        self.latest_block = latest_block
        self.events: list[Event] = []
        self.calls: list[str] = []
        self.requests = 0
        self._lock = threading.Lock()
        self._n = 0

    # ---- chain building -------------------------------------------------------------------
    def ts(self, block: int) -> int:
        if block <= self.upgrade_block:
            return self.genesis_ts + 2 * block
        return self.genesis_ts + 2 * self.upgrade_block + (block - self.upgrade_block) // 5

    def _hash(self) -> str:
        self._n += 1
        return "0x" + f"{self._n:064x}"

    def eth(self, block: int, frm: str, to: str, wei: int = 10**15) -> Event:
        e = Event(block, "eth", frm.lower(), to.lower(), wei, self._hash(), tx_index=len(self.events) % 7)
        self.events.append(e)
        return e

    def usdc(
        self,
        block: int,
        frm: str,
        to: str,
        amount_usdc: float = 5.0,
        submitter: str | None = None,
        eip3009: bool = False,
    ) -> Event:
        e = Event(
            block,
            "usdc",
            frm.lower(),
            to.lower(),
            int(round(amount_usdc * 1_000_000)),
            self._hash(),
            tx_index=len(self.events) % 7,
            submitter=(submitter or frm).lower(),
            eip3009=eip3009,
        )
        self.events.append(e)
        return e

    def tx(self, block: int, frm: str, to: str) -> Event:
        e = Event(block, "tx", frm.lower(), to.lower(), 0, self._hash())
        self.events.append(e)
        return e

    # ---- state -----------------------------------------------------------------------------
    def _nonce(self, addr: str, block: int) -> int:
        return sum(
            1
            for e in self.events
            if e.block <= block
            and ((e.kind in ("eth", "tx") and e.frm == addr) or (e.kind == "usdc" and e.submitter == addr and not e.eip3009))
        )

    def _eth(self, addr: str, block: int) -> int:
        bal = 0
        for e in self.events:
            if e.kind == "eth" and e.block <= block:
                bal += e.value if e.to == addr else 0
                bal -= e.value if e.frm == addr else 0
        return max(0, bal)

    def _usdc(self, addr: str, block: int) -> int:
        bal = 0
        for e in self.events:
            if e.kind == "usdc" and e.block <= block:
                bal += e.value if e.to == addr else 0
                bal -= e.value if e.frm == addr else 0
        return max(0, bal)

    def _block_arg(self, tag: Any) -> int:
        if tag in ("latest", None):
            return self.latest_block
        return min(self.latest_block, int(tag, 16))

    # ---- JSON-RPC --------------------------------------------------------------------------
    def single(self, method: str, params: list[Any]) -> Any:
        with self._lock:
            self.calls.append(method)
            self.requests += 1
        return self._dispatch(method, params)

    def batch(self, calls: list[tuple[str, list[Any]]], chunk_size: int = 40, strict: bool = False) -> list[Any]:
        with self._lock:
            self.requests += 1
            self.calls.extend(m for m, _ in calls)
        return [self._dispatch(m, p) for m, p in calls]

    def _dispatch(self, method: str, params: list[Any]) -> Any:
        if method == "eth_getBlockByNumber":
            b = self._block_arg(params[0])
            blk: dict[str, Any] = {"number": hex(b), "timestamp": hex(self.ts(b))}
            if len(params) > 1 and params[1]:
                blk["transactions"] = [
                    {
                        "hash": e.tx_hash,
                        "from": e.frm if e.kind != "usdc" else e.submitter,
                        "to": e.to if e.kind != "usdc" else USDC_BASE,
                        "value": hex(e.value if e.kind == "eth" else 0),
                        "transactionIndex": hex(e.tx_index),
                    }
                    for e in self.events
                    if e.block == b
                ]
            return blk
        if method == "eth_getTransactionCount":
            return hex(self._nonce(params[0].lower(), self._block_arg(params[1])))
        if method == "eth_getBalance":
            return hex(self._eth(params[0].lower(), self._block_arg(params[1])))
        if method == "eth_call":
            data = params[0]["data"]
            addr = "0x" + data[-40:]
            return "0x" + f"{self._usdc(addr, self._block_arg(params[1])):064x}"
        if method == "eth_getCode":
            return "0x"
        if method == "eth_getLogs":
            return self._logs(params[0])
        if method == "eth_getTransactionReceipt":
            return self._receipt(params[0])
        raise NotImplementedError(method)

    @staticmethod
    def _match(filt: Any, value: str) -> bool:
        if filt is None:
            return True
        if isinstance(filt, list):
            return value in [f.lower() for f in filt]
        return value == str(filt).lower()

    def _log_for(self, e: Event) -> dict[str, Any]:
        return {
            "address": USDC_BASE,
            "topics": [TOPIC_TRANSFER, pad(e.frm), pad(e.to)],
            "data": "0x" + f"{e.value:064x}",
            "blockNumber": hex(e.block),
            "blockTimestamp": hex(self.ts(e.block)),
            "transactionHash": e.tx_hash,
            "transactionIndex": hex(e.tx_index),
            "logIndex": "0x0",
        }

    def _logs(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        lo, hi = int(f["fromBlock"], 16), int(f["toBlock"], 16)
        topics = f.get("topics") or []
        out = []
        for e in self.events:
            if e.kind != "usdc" or not (lo <= e.block <= hi):
                continue
            t = [TOPIC_TRANSFER, pad(e.frm), pad(e.to)]
            if all(self._match(topics[i] if i < len(topics) else None, t[i]) for i in range(3)):
                out.append(self._log_for(e))
        return out

    def _receipt(self, txh: str) -> dict[str, Any] | None:
        for e in self.events:
            if e.tx_hash == txh:
                logs = [self._log_for(e)]
                if e.eip3009:
                    logs.append({"address": USDC_BASE, "topics": [TOPIC_AUTHORIZATION_USED, pad(e.frm), "0x" + "ab" * 32]})
                return {"status": "0x1", "from": e.submitter, "to": USDC_BASE, "logs": logs}
        return None
