"""Base mainnet JSON-RPC client and block-timestamp-accurate settlement fetcher.

Uses real block headers and ``blockTimestamp`` fields (never a fixed block time,
accounting for Base's 200 ms blocks since 2026-11-05).
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from .log_parser import (
    TOPIC_AUTHORIZATION_USED,
    TOPIC_TRANSFER,
    USDC_BASE,
    Settlement,
    match_facilitator,
    normalize_address,
)
from .registry import facilitator_map

DEFAULT_BASE_RPCS = [
    "https://base-rpc.publicnode.com",
    "https://mainnet.base.org",
    "https://base.drpc.org",
    "https://1rpc.io/base",
]
SECONDS_PER_DAY = 86400
DEFAULT_CHUNK_BLOCKS = 40_000


def get_configured_rpcs(rpc_url: str | None = None) -> list[str]:
    """Return RPC URLs from explicit argument, X402_BASE_RPC_URL / BASE_RPC_URL env, or defaults."""
    if rpc_url:
        return [u.strip() for u in rpc_url.split(",") if u.strip()]
    env_url = os.environ.get("X402_BASE_RPC_URL") or os.environ.get("BASE_RPC_URL")
    if env_url:
        return [u.strip() for u in env_url.split(",") if u.strip()]
    return list(DEFAULT_BASE_RPCS)


def _pad_topic_address(addr: str) -> str:
    clean = normalize_address(addr).removeprefix("0x")
    return "0x" + ("0" * 24) + clean


class RpcClient:
    """Minimal keyless JSON-RPC client with endpoint rotation and retries."""

    def __init__(
        self,
        urls: list[str] | None = None,
        timeout: float = 20.0,
        max_rps: float = 8.0,
        count_batch_items: bool = False,
    ):
        self.urls = urls or get_configured_rpcs()
        self.timeout = timeout
        self._idx = 0
        self._lock = threading.Lock()
        # Client-side rate limit across threads: at most ``max_rps`` requests per second. With
        # ``count_batch_items`` every call inside a batch counts (mainnet.base.org limits that way).
        self._min_interval = 1.0 / max_rps if max_rps and max_rps > 0 else 0.0
        self.count_batch_items = count_batch_items
        self._next_slot = 0.0
        self.requests = 0

    def _throttle(self, weight: int = 1) -> None:
        if self._min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._min_interval * max(1, weight)
            self.requests += 1
        delay = slot - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def _next_idx(self) -> int:
        with self._lock:
            return self._idx

    def _rotate(self, failed_idx: int) -> None:
        with self._lock:
            if self._idx == failed_idx:
                self._idx = (self._idx + 1) % len(self.urls)

    def call(self, payload: Any, retries: int = 6, strict_batch: bool = False) -> Any:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "x402-payer-signals",
        }
        start_idx = self._next_idx()
        last_err: Exception | None = None

        for attempt in range(retries):
            url_idx = (start_idx + attempt) % len(self.urls)
            url = self.urls[url_idx]
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                self._throttle(len(payload) if self.count_batch_items and isinstance(payload, list) else 1)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
                if isinstance(data, dict) and data.get("error"):
                    raise RuntimeError(f"RPC error from {url}: {data['error']}")
                if isinstance(payload, list):
                    if not isinstance(data, list):
                        raise RuntimeError(f"Expected batch list from {url}")
                    if strict_batch:
                        errs = [item.get("error") for item in data if isinstance(item, dict) and item.get("error")]
                        if errs or len(data) != len(payload):
                            raise RuntimeError(f"Batch item error from {url}: {errs[:1] or 'missing items'}")
                return data
            except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, json.JSONDecodeError) as exc:
                last_err = exc
                self._rotate(url_idx)
                if attempt + 1 < retries:
                    limited = "limit" in str(exc).lower() or "429" in str(exc)
                    time.sleep(min(8.0, (1.5 if limited else 0.25) * (attempt + 1)))

        raise RuntimeError(f"All Base RPC calls failed: {last_err}")

    def single(self, method: str, params: list[Any]) -> Any:
        resp = self.call({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return resp.get("result")

    def batch(self, calls: list[tuple[str, list[Any]]], chunk_size: int = 40, strict: bool = False) -> list[Any]:
        """Run calls as JSON-RPC batches. ``strict`` retries on another endpoint when any item errors."""
        out: list[Any] = []
        for i in range(0, len(calls), chunk_size):
            chunk = calls[i : i + chunk_size]
            payload = [
                {"jsonrpc": "2.0", "id": idx, "method": m, "params": p}
                for idx, (m, p) in enumerate(chunk)
            ]
            res = self.call(payload, strict_batch=strict)
            by_id = {item["id"]: item.get("result") for item in res if isinstance(item, dict) and "id" in item}
            for idx in range(len(chunk)):
                out.append(by_id.get(idx))
        return out


class BlockTimeIndex:
    """Block-number <-> Unix-timestamp resolver backed solely by real block headers.

    Works at 2 s blocks, 200 ms blocks (Base Denim), or across upgrade boundaries
    without assuming a fixed block time.
    """

    def __init__(
        self,
        rpc: RpcClient | None,
        latest_block: int,
        latest_ts: int,
        block_timestamps: dict[int, int] | None = None,
    ):
        self.rpc = rpc
        self.latest_block = int(latest_block)
        self.latest_ts = int(latest_ts)
        self._cache: dict[int, int] = {self.latest_block: self.latest_ts}
        if block_timestamps:
            for bn, ts in block_timestamps.items():
                self._cache[int(bn)] = int(ts)

    def get_block_timestamp(self, block_number: int) -> int:
        bn = max(1, min(self.latest_block, int(block_number)))
        if bn in self._cache:
            return self._cache[bn]
        if self.rpc is None:
            raise RuntimeError(f"Block {bn} timestamp not in offline cache and no RPC client provided")
        blk = self.rpc.single("eth_getBlockByNumber", [hex(bn), False])
        if not isinstance(blk, dict) or "timestamp" not in blk:
            raise RuntimeError(f"eth_getBlockByNumber({bn}) returned invalid block header")
        ts = int(blk["timestamp"], 16) if isinstance(blk["timestamp"], str) else int(blk["timestamp"])
        self._cache[bn] = ts
        return ts

    def resolve_block_timestamps(self, block_numbers: set[int] | list[int]) -> dict[int, int]:
        missing = sorted({max(1, min(self.latest_block, int(bn))) for bn in block_numbers} - set(self._cache.keys()))
        if missing:
            if self.rpc is None:
                raise RuntimeError(f"Missing {len(missing)} block timestamps in offline mode")
            calls = [("eth_getBlockByNumber", [hex(bn), False]) for bn in missing]
            results = self.rpc.batch(calls, chunk_size=40)
            for bn, blk in zip(missing, results):
                if isinstance(blk, dict) and "timestamp" in blk:
                    ts = int(blk["timestamp"], 16) if isinstance(blk["timestamp"], str) else int(blk["timestamp"])
                    self._cache[bn] = ts
        return {
            int(bn): self._cache[max(1, min(self.latest_block, int(bn)))]
            for bn in block_numbers
            if max(1, min(self.latest_block, int(bn))) in self._cache
        }

    def estimate_local_block_time(self, reference_block: int | None = None, span_blocks: int = 1000) -> float:
        hi_b = max(2, min(self.latest_block, int(reference_block) if reference_block is not None else self.latest_block))
        lo_b = max(1, hi_b - max(10, int(span_blocks)))
        hi_t = self.get_block_timestamp(hi_b)
        lo_t = self.get_block_timestamp(lo_b)
        dt = max(1, hi_t - lo_t)
        db = max(1, hi_b - lo_b)
        return max(0.05, min(60.0, dt / db))

    def _bracket(self, target_ts: int) -> tuple[tuple[int, int], tuple[int, int]]:
        ordered = sorted(self._cache.items())
        lo: tuple[int, int] | None = None
        hi: tuple[int, int] | None = None
        for bn, ts in ordered:
            if ts <= target_ts:
                lo = (bn, ts)
            if ts >= target_ts and hi is None:
                hi = (bn, ts)
        if hi is None:
            hi = (self.latest_block, self.latest_ts)
        if lo is None:
            earliest_b, earliest_t = ordered[0]
            rate = self.estimate_local_block_time(earliest_b)
            step_blocks = max(100, int((earliest_t - target_ts) / rate * 1.08))
            cur_b, cur_t = earliest_b, earliest_t
            while cur_t > target_ts and cur_b > 1:
                next_b = max(1, cur_b - step_blocks)
                next_t = self.get_block_timestamp(next_b)
                if next_t <= target_ts:
                    lo = (next_b, next_t)
                    hi = (cur_b, cur_t)
                    break
                hi = (next_b, next_t)
                seg_rate = max(0.05, (cur_t - next_t) / max(1, cur_b - next_b))
                step_blocks = max(step_blocks, int((next_t - target_ts) / seg_rate * 1.15) + 100)
                cur_b, cur_t = next_b, next_t
            if lo is None:
                lo = (1, self.get_block_timestamp(1))
        return lo, hi

    def find_block_at_timestamp(self, target_ts: int, round_up: bool = True, tolerance_sec: int = 5) -> int:
        target = int(target_ts)
        if target >= self.latest_ts:
            return self.latest_block
        (lo_b, lo_t), (hi_b, hi_t) = self._bracket(target)
        if target <= lo_t:
            return lo_b
        if target >= hi_t:
            return hi_b

        for step in range(40):
            if hi_b - lo_b <= 1:
                return hi_b if round_up else lo_b
            if hi_t > lo_t and step % 3 != 2:
                frac = (target - lo_t) / (hi_t - lo_t)
                mid_b = lo_b + int(round(frac * (hi_b - lo_b)))
                mid_b = max(lo_b + 1, min(hi_b - 1, mid_b))
            else:
                mid_b = (lo_b + hi_b) // 2
            mid_t = self.get_block_timestamp(mid_b)
            if abs(mid_t - target) <= tolerance_sec:
                return mid_b
            if mid_t < target:
                lo_b, lo_t = mid_b, mid_t
            else:
                hi_b, hi_t = mid_b, mid_t
        return hi_b if round_up else lo_b


def _fetch_logs_chunked(
    rpc: RpcClient,
    topics: list[Any],
    start_b: int,
    end_b: int,
    chunk_blocks: int = DEFAULT_CHUNK_BLOCKS,
    workers: int = 4,
    address: str = USDC_BASE,
) -> list[dict[str, Any]]:
    ranges: list[tuple[int, int]] = []
    cur = start_b
    while cur <= end_b:
        hi = min(end_b, cur + chunk_blocks - 1)
        ranges.append((cur, hi))
        cur = hi + 1

    def _get_range(lo: int, hi: int) -> list[dict[str, Any]]:
        try:
            res = rpc.single(
                "eth_getLogs",
                [{"address": address, "topics": topics, "fromBlock": hex(lo), "toBlock": hex(hi)}],
            )
            return res if isinstance(res, list) else []
        except RuntimeError:
            if hi - lo <= 1000:
                raise
            mid = (lo + hi) // 2
            return _get_range(lo, mid) + _get_range(mid + 1, hi)

    all_logs: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_get_range, lo, hi) for lo, hi in ranges]
        for fut in as_completed(futs):
            all_logs.extend(fut.result())
    return all_logs


@dataclass
class SellerFetch:
    """Settlements plus the context the funding lookup needs (all public chain data)."""

    seller: str
    settlements: list[Settlement]
    latest_block: int
    latest_ts: int
    window_start_block: int
    # Senders of USDC transfers to the seller in the window that are NOT x402 settlements.
    non_x402_incoming_senders: set[str] = field(default_factory=set)
    unmatched_eip3009_txs: int = 0
    missing_receipts: int = 0


def fetch_seller_window(
    seller: str,
    days: float = 1.0,
    rpc_url: str | None = None,
    eip3009_only: bool = True,
    require_known_facilitator: bool = True,
    rpc: RpcClient | None = None,
) -> SellerFetch:
    """Fetch public Base mainnet USDC settlements to ``seller`` over the last ``days`` days.

    Uses real block timestamps (never a fixed block time). When ``eip3009_only`` is True (default),
    a transfer counts only when the same transaction emits USDC ``AuthorizationUsed`` for that payer
    (EIP-3009). When ``require_known_facilitator`` is also True (default), the transaction must be
    submitted (tx.from) or routed (tx.to) by an address in the bundled x402 facilitator registry,
    the same rule the x402-traffic-classifier uses.
    """
    seller_norm = normalize_address(seller)
    if not seller_norm:
        raise ValueError(f"Invalid seller address: {seller!r}")
    if days <= 0:
        raise ValueError("days must be > 0")

    rpc = rpc or RpcClient(urls=get_configured_rpcs(rpc_url))
    latest_blk = rpc.single("eth_getBlockByNumber", ["latest", False])
    if not isinstance(latest_blk, dict):
        raise RuntimeError("Failed to fetch latest Base block header")
    latest_bn = int(latest_blk["number"], 16)
    latest_ts = int(latest_blk["timestamp"], 16)

    bidx = BlockTimeIndex(rpc, latest_block=latest_bn, latest_ts=latest_ts)
    start_ts = int(latest_ts - days * SECONDS_PER_DAY)
    start_bn = bidx.find_block_at_timestamp(start_ts, round_up=True)
    result = SellerFetch(
        seller=seller_norm,
        settlements=[],
        latest_block=latest_bn,
        latest_ts=latest_ts,
        window_start_block=start_bn,
    )

    transfer_logs = _fetch_logs_chunked(
        rpc=rpc,
        topics=[TOPIC_TRANSFER, None, _pad_topic_address(seller_norm)],
        start_b=start_bn,
        end_b=latest_bn,
    )
    if not transfer_logs:
        return result

    # Resolve timestamps from log.blockTimestamp first, falling back to eth_getBlockByNumber
    missing_ts_blocks: set[int] = set()
    parsed_transfers: list[dict[str, Any]] = []
    seen_logs: set[tuple[str, int]] = set()
    for lg in transfer_logs:
        if lg.get("removed"):
            continue
        topics = lg.get("topics") or []
        if len(topics) < 3:
            continue
        payer = normalize_address(topics[1])
        pay_to = normalize_address(topics[2])
        if not payer or pay_to != seller_norm:
            continue
        txh = (lg.get("transactionHash") or "").lower()
        if lg.get("logIndex") is not None:
            log_key = (txh, _hex_or_int(lg.get("logIndex")))
            if log_key in seen_logs:  # overlapping chunk retries can return a log twice
                continue
            seen_logs.add(log_key)
        bn = _hex_or_int(lg.get("blockNumber"))
        ts_raw = lg.get("blockTimestamp")
        ts = _hex_or_int(ts_raw) if ts_raw is not None else 0
        if not ts:
            missing_ts_blocks.add(bn)
        raw_val = int(lg.get("data") or "0x0", 16)
        amt = round(raw_val / 1_000_000.0, 6)
        if amt <= 0:
            continue
        parsed_transfers.append({
            "tx_hash": txh,
            "block_number": bn,
            "timestamp": ts,
            "payer": payer,
            "pay_to": pay_to,
            "amount_usdc": amt,
        })

    if missing_ts_blocks:
        resolved = bidx.resolve_block_timestamps(missing_ts_blocks)
        for item in parsed_transfers:
            if not item["timestamp"]:
                item["timestamp"] = resolved.get(item["block_number"], 0)

    tx_meta: dict[str, tuple[str, str]] = {}
    if eip3009_only:
        fac_map = facilitator_map()
        unique_txs = sorted({item["tx_hash"] for item in parsed_transfers if item["tx_hash"]})
        receipts = rpc.batch(
            [("eth_getTransactionReceipt", [txh]) for txh in unique_txs], chunk_size=30, strict=True
        )
        # A receipt can still come back empty (endpoint lag or a dropped batch item). Retry those
        # one by one; a transfer whose receipt stays unknown is dropped and counted, never
        # misfiled as a non-x402 transfer.
        for i, (txh, rec) in enumerate(zip(unique_txs, receipts)):
            if not isinstance(rec, dict):
                try:
                    receipts[i] = rpc.single("eth_getTransactionReceipt", [txh])
                except RuntimeError:
                    receipts[i] = None
        authorizers_by_tx: dict[str, set[str]] = {}
        authorizers_seen: set[str] = set()
        unknown_txs: set[str] = set()
        for txh, rec in zip(unique_txs, receipts):
            if not isinstance(rec, dict):
                unknown_txs.add(txh)
                continue
            if str(rec.get("status") or "0x1").lower() in ("0x0", "0"):
                continue
            auths = {
                normalize_address(lg["topics"][1])
                for lg in (rec.get("logs") or [])
                if isinstance(lg, dict)
                and normalize_address(lg.get("address")) == USDC_BASE
                and len(lg.get("topics") or []) >= 2
                and str(lg["topics"][0]).lower() == TOPIC_AUTHORIZATION_USED
            }
            if not auths:
                continue
            authorizers_seen.add(txh)
            matched = match_facilitator(rec.get("from"), rec.get("to"), fac_map)
            if matched is None:
                if require_known_facilitator:
                    result.unmatched_eip3009_txs += 1
                    continue
                matched = ("Unknown", normalize_address(rec.get("from")))
            authorizers_by_tx[txh] = auths
            tx_meta[txh] = matched
        kept: list[dict[str, Any]] = []
        result.missing_receipts = len(unknown_txs)
        for t in parsed_transfers:
            if t["tx_hash"] in unknown_txs:
                continue
            if t["payer"] in authorizers_by_tx.get(t["tx_hash"], ()):
                kept.append(t)
            elif t["tx_hash"] not in tx_meta and t["tx_hash"] in authorizers_seen:
                continue  # x402-shaped but submitted outside the registry: neither settlement nor funding
            else:
                result.non_x402_incoming_senders.add(t["payer"])
        parsed_transfers = kept

    settlements = [
        Settlement(
            tx_hash=item["tx_hash"],
            block_number=item["block_number"],
            timestamp=int(item["timestamp"]),
            payer=item["payer"],
            pay_to=item["pay_to"],
            amount_usdc=item["amount_usdc"],
            facilitator=tx_meta.get(item["tx_hash"], ("Unknown", ""))[0],
            facilitator_address=tx_meta.get(item["tx_hash"], ("Unknown", ""))[1],
            method="transferWithAuthorization" if eip3009_only else "erc20Transfer",
        )
        for item in parsed_transfers
    ]
    settlements.sort(key=lambda s: (s.timestamp, s.block_number, s.tx_hash))
    result.settlements = settlements
    return result


def fetch_seller_settlements(
    seller: str,
    days: float = 1.0,
    rpc_url: str | None = None,
    eip3009_only: bool = True,
    require_known_facilitator: bool = True,
) -> list[Settlement]:
    """Fetch public Base mainnet x402 settlements to ``seller``; see ``fetch_seller_window``."""
    return fetch_seller_window(
        seller,
        days=days,
        rpc_url=rpc_url,
        eip3009_only=eip3009_only,
        require_known_facilitator=require_known_facilitator,
    ).settlements


def _hex_or_int(v: Any) -> int:
    if v is None:
        return 0
    if isinstance(v, str):
        return int(v, 16) if v.startswith("0x") else int(v)
    return int(v)
