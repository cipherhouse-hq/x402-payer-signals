"""Funder and wallet-age lookup from public Base JSON-RPC, with no explorer and no API key.

What it finds for each payer (all public chain data):

* **First activity block** (wallet age): the earliest block in a bounded lookback where the wallet
  shows any state (nonce > 0, ETH balance > 0 or USDC balance > 0), found by bisection over
  archive state. Ages come from that block's real header timestamp, never from a block-time
  guess (Base moved to 200 ms blocks on 2026-11-05).
* **First funding transfer**: inside that block, the ETH transaction or USDC ``Transfer`` that
  first sent value to the wallet, and its sender (the first funder).
* **Window USDC funders**: senders of USDC to the payer during the fetch window, as in the
  x402-traffic-classifier operator-test trace.
* **Funder fan-out**: the classifier's high-fan-out filter on every candidate funder
  (nonce >= 50,000, > 20 unrelated funded addresses, or > 500 recipients), so exchange hot wallets,
  bridges, routers and faucets are annotated as confounds instead of common-funder evidence.

Limits (also in docs/method.md): wallets already active before the lookback start are reported as
"older than lookback" with no first funder; ETH sent by a contract (internal transfer) has no log
and shows up as funder "unknown"; bisection finds a transition from empty to active, so a wallet that
was emptied to zero and refilled can look younger than it is.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .funding import (
    HIGH_NONCE_FUNDER_CUTOFF,
    MAX_PAYTO_OUTGOING_RECIPIENTS,
    MAX_UNRELATED_FUNDER_FANOUT,
    ZERO_ADDRESS,
    unrelated_funded_payers,
)
from .log_parser import TOPIC_TRANSFER, USDC_BASE, normalize_address
from .registry import facilitator_map
from .rpc import (
    SECONDS_PER_DAY,
    BlockTimeIndex,
    RpcClient,
    SellerFetch,
    _fetch_logs_chunked,
    _hex_or_int,
    _pad_topic_address,
)

FUNDING_SCHEMA = "x402-payer-signals/funding@1"
# mainnet.base.org serves archive state without a key. base.drpc.org is the fallback for single
# calls (its free tier rejects batches of more than 3 calls).
DEFAULT_ARCHIVE_RPCS = ["https://mainnet.base.org", "https://base.drpc.org"]
DEFAULT_LOOKBACK_DAYS = 730.0
TOPIC_BATCH = 100
ARCHIVE_BATCH = 15
ARCHIVE_CALLS_PER_SECOND = 18.0  # mainnet.base.org allows 25 calls/s, counting batch items


def make_archive_client(archive_rpc_url: str | None = None, max_calls_per_second: float = ARCHIVE_CALLS_PER_SECOND) -> RpcClient:
    return RpcClient(urls=get_archive_rpcs(archive_rpc_url), max_rps=max_calls_per_second, count_batch_items=True)
BALANCE_OF = "0x70a08231"


def get_archive_rpcs(archive_rpc_url: str | None = None) -> list[str]:
    """Archive-capable RPC URLs: explicit argument, ``X402_BASE_ARCHIVE_RPC_URL`` env, or the default."""
    raw = archive_rpc_url or os.environ.get("X402_BASE_ARCHIVE_RPC_URL")
    if raw:
        return [u.strip() for u in raw.split(",") if u.strip()]
    return list(DEFAULT_ARCHIVE_RPCS)


def default_cache_path() -> Path:
    base = os.environ.get("X402_SIGNALS_CACHE_DIR")
    root = Path(base) if base else Path.home() / ".cache" / "x402-payer-signals"
    return root / "first_funding.json"


@dataclass
class FirstFunding:
    address: str
    searched_from_block: int
    first_active_block: int | None = None
    first_active_ts: int | None = None
    older_than_lookback: bool = False
    funder: str | None = None
    asset: str | None = None  # "ETH" | "USDC" | "USDC_MINT" | "self" | "unknown"
    tx_hash: str | None = None


class FirstFundingCache:
    """JSON cache of first-activity results. First activity never changes once found, so entries
    are reused whenever the cached search started at or before the requested lookback start."""

    def __init__(self, path: Path | None):
        self.path = path
        self.entries: dict[str, dict[str, Any]] = {}
        if path and path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.entries = {k: v for k, v in raw.get("entries", {}).items() if isinstance(v, dict)}
            except (OSError, json.JSONDecodeError):
                self.entries = {}

    def get(self, addr: str, lo_block: int) -> FirstFunding | None:
        e = self.entries.get(addr)
        if not e or int(e.get("searched_from_block", 1 << 62)) > lo_block:
            return None
        try:
            return FirstFunding(**e)
        except TypeError:
            return None

    def put(self, ff: FirstFunding) -> None:
        self.entries[ff.address] = asdict(ff)

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "entries": self.entries}, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


def _log(msg: str, quiet: bool) -> None:
    if not quiet:
        print(f"[funding] {msg}", file=sys.stderr, flush=True)


def _state_calls(addr: str, block: int) -> list[tuple[str, list[Any]]]:
    tag = hex(block)
    data = BALANCE_OF + "0" * 24 + addr.removeprefix("0x")
    return [
        ("eth_getTransactionCount", [addr, tag]),
        ("eth_getBalance", [addr, tag]),
        ("eth_call", [{"to": USDC_BASE, "data": data}, tag]),
    ]


def _nonzero(v: Any) -> bool:
    if not isinstance(v, str) or not v.startswith("0x"):
        return False
    try:
        return int(v, 16) > 0
    except ValueError:
        return False


def _active_at(archive: Any, probes: list[tuple[str, int]]) -> dict[tuple[str, int], bool]:
    calls: list[tuple[str, list[Any]]] = []
    for addr, b in probes:
        calls.extend(_state_calls(addr, b))
    res = archive.batch(calls, chunk_size=ARCHIVE_BATCH, strict=True)
    out: dict[tuple[str, int], bool] = {}
    for i, key in enumerate(probes):
        out[key] = any(_nonzero(x) for x in res[3 * i : 3 * i + 3])
    return out


def _funding_in_block(archive: Any, addr: str, block: int) -> tuple[int, str | None, str, str | None]:
    """Return (block_ts, funder, asset, tx_hash) for the first value received by ``addr`` in ``block``."""
    blk = archive.single("eth_getBlockByNumber", [hex(block), True]) or {}
    ts = _hex_or_int(blk.get("timestamp"))
    cands: list[tuple[int, int, str | None, str, str | None]] = []
    for tx in blk.get("transactions") or []:
        if not isinstance(tx, dict):
            continue
        idx = _hex_or_int(tx.get("transactionIndex"))
        to = normalize_address(tx.get("to"))
        frm = normalize_address(tx.get("from"))
        if to == addr and _nonzero(tx.get("value")):
            cands.append((idx, 0, frm, "ETH", str(tx.get("hash") or "").lower()))
        elif frm == addr:
            cands.append((idx, 0, None, "self", str(tx.get("hash") or "").lower()))
    logs = archive.single(
        "eth_getLogs",
        [{
            "address": USDC_BASE,
            "topics": [TOPIC_TRANSFER, None, _pad_topic_address(addr)],
            "fromBlock": hex(block),
            "toBlock": hex(block),
        }],
    ) or []
    for lg in logs:
        topics = lg.get("topics") or []
        if len(topics) < 3 or not _nonzero(lg.get("data")):
            continue
        frm = normalize_address(topics[1])
        asset = "USDC_MINT" if frm == ZERO_ADDRESS else "USDC"
        cands.append((
            _hex_or_int(lg.get("transactionIndex")),
            _hex_or_int(lg.get("logIndex")),
            frm,
            asset,
            str(lg.get("transactionHash") or "").lower(),
        ))
    if not cands:
        return ts, None, "unknown", None
    _, _, funder, asset, txh = min(cands, key=lambda c: (c[0], c[1]))
    return ts, funder, asset, txh


def find_first_funding(
    archive: Any,
    first_seen_block: dict[str, int],
    lookback_start_block: int,
    cache: FirstFundingCache | None = None,
    quiet: bool = True,
) -> dict[str, FirstFunding]:
    """Bisect archive state for each address's first active block within the lookback, then read
    the funding transfer in that block. ``first_seen_block`` maps address -> a block where it is
    known to be active (its first settlement in the window): the upper bound of the search."""
    lo0 = int(lookback_start_block)
    out: dict[str, FirstFunding] = {}
    todo: dict[str, list[int]] = {}
    for addr, hi in sorted(first_seen_block.items()):
        hit = cache.get(addr, lo0) if cache else None
        if hit is not None:
            out[addr] = hit
            continue
        if hi <= lo0:
            out[addr] = FirstFunding(addr, lo0, older_than_lookback=True)
            continue
        todo[addr] = [lo0, int(hi)]

    if todo:
        start_state = _active_at(archive, [(a, lo0) for a in todo])
        for a in list(todo):
            if start_state[(a, lo0)]:
                out[a] = FirstFunding(a, lo0, older_than_lookback=True)
                del todo[a]
        rounds = 0
        while todo:
            rounds += 1
            probes = []
            for a, (lo, hi) in todo.items():
                if hi - lo > 1:
                    probes.append((a, (lo + hi) // 2))
            if not probes:
                break
            if rounds % 5 == 1:
                _log(f"bisection round {rounds}: {len(probes)} addresses still narrowing", quiet)
            state = _active_at(archive, probes)
            for (a, mid), active in state.items():
                if active:
                    todo[a][1] = mid
                else:
                    todo[a][0] = mid
        _log(f"bisection finished in {rounds} rounds for {len(todo)} addresses", quiet)
        failed = 0
        for a, (_lo, hi) in sorted(todo.items()):
            try:
                ts, funder, asset, txh = _funding_in_block(archive, a, hi)
            except RuntimeError:
                failed += 1  # keep the age-less result out of the cache so a rerun retries it
                out[a] = FirstFunding(address=a, searched_from_block=lo0, first_active_block=hi, asset="unknown")
                continue
            ff = FirstFunding(
                address=a,
                searched_from_block=lo0,
                first_active_block=hi,
                first_active_ts=ts or None,
                funder=funder,
                asset=asset,
                tx_hash=txh,
            )
            out[a] = ff
            if cache:
                cache.put(ff)
        if failed:
            _log(f"could not read the funding block for {failed} addresses", quiet)
    if cache:
        for ff in out.values():
            if ff.older_than_lookback:
                cache.put(ff)
        cache.save()
    return out


def _transfer_edges(
    rpc: Any,
    senders: list[str] | None,
    recipients: list[str] | None,
    start_b: int,
    end_b: int,
) -> list[tuple[str, str]]:
    topics: list[Any] = [
        TOPIC_TRANSFER,
        [_pad_topic_address(a) for a in senders] if senders else None,
        [_pad_topic_address(a) for a in recipients] if recipients else None,
    ]
    logs = _fetch_logs_chunked(rpc, topics, start_b, end_b)
    edges: list[tuple[str, str]] = []
    for lg in logs:
        t = lg.get("topics") or []
        if len(t) >= 3 and _nonzero(lg.get("data")) and not lg.get("removed"):
            edges.append((normalize_address(t[1]), normalize_address(t[2])))
    return edges


def _outgoing_recipients(
    rpc: Any, funders: list[str], start_b: int, end_b: int, failed: set[str]
) -> dict[str, set[str]]:
    """Distinct USDC recipients per funder in the window. A funder whose logs cannot be fetched even
    alone (result too large for the RPC) is recorded in ``failed``: that is itself a fan-out sign."""
    out: dict[str, set[str]] = {f: set() for f in funders}
    if not funders:
        return out
    try:
        for frm, to in _transfer_edges(rpc, funders, None, start_b, end_b):
            if frm in out and to:
                out[frm].add(to)
    except RuntimeError:
        if len(funders) == 1:
            failed.add(funders[0])
            return out
        mid = len(funders) // 2
        out.update(_outgoing_recipients(rpc, funders[:mid], start_b, end_b, failed))
        out.update(_outgoing_recipients(rpc, funders[mid:], start_b, end_b, failed))
    return out


def lookup_funding(
    fetch: SellerFetch,
    rpc: RpcClient,
    archive: RpcClient | None = None,
    lookback_days: float = DEFAULT_LOOKBACK_DAYS,
    cache_path: Path | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """Build the funding report for a fetched seller window. Returns a JSON-serialisable dict
    (schema ``x402-payer-signals/funding@1``) that ``score_settlements_with_funding`` consumes."""
    archive = archive or make_archive_client()
    seller = fetch.seller
    settlements = fetch.settlements
    payers = sorted({s.payer for s in settlements})
    first_block: dict[str, int] = {}
    for s in settlements:
        first_block[s.payer] = min(first_block.get(s.payer, s.block_number), s.block_number)
    first_block[seller] = min([s.block_number for s in settlements] or [fetch.latest_block])

    bidx = BlockTimeIndex(rpc, fetch.latest_block, fetch.latest_ts)
    lookback_start_ts = int(fetch.latest_ts - lookback_days * SECONDS_PER_DAY)
    lookback_start_block = bidx.find_block_at_timestamp(lookback_start_ts, round_up=True)
    w0, w1 = fetch.window_start_block, fetch.latest_block

    _log(f"first funding + wallet age for {len(payers)} payers (lookback {lookback_days:g} days)", quiet)
    cache = FirstFundingCache(cache_path) if cache_path else None
    errors: list[str] = []
    try:
        first = find_first_funding(archive, first_block, lookback_start_block, cache=cache, quiet=quiet)
    except RuntimeError as exc:
        # Wallet age and first funder need archive state; keep going with window data only.
        errors.append(f"first-funding lookup failed: {exc}")
        _log(errors[-1], quiet)
        first = {a: FirstFunding(a, lookback_start_block) for a in first_block}

    _log("window USDC funders, seller outflows, payer nonces and bytecode", quiet)
    payer_set = set(payers)
    window_funders: dict[str, set[str]] = {p: set() for p in payers}
    for i in range(0, len(payers), TOPIC_BATCH):
        for frm, to in _transfer_edges(rpc, None, payers[i : i + TOPIC_BATCH], w0, w1):
            if to in window_funders and frm and frm != to:
                window_funders[to].add(frm)
    seller_out = {to for frm, to in _transfer_edges(rpc, [seller], None, w0, w1) if to and to != seller}

    state = rpc.batch(
        [c for p in payers for c in (("eth_getTransactionCount", [p, "latest"]), ("eth_getCode", [p, "latest"]))],
        chunk_size=40,
        strict=True,
    )
    payer_nonce = {p: _hex_or_int(state[2 * i]) for i, p in enumerate(payers)}
    payer_code = {p: str(state[2 * i + 1] or "0x") for i, p in enumerate(payers)}

    payer_funders: dict[str, set[str]] = {}
    for p in payers:
        fs = set(window_funders.get(p, set()))
        ff = first.get(p)
        if ff and ff.funder:
            fs.add(ff.funder)
        fs.discard(p)
        payer_funders[p] = fs

    seller_ff = first.get(seller)
    pay_to_funders = set(fetch.non_x402_incoming_senders)
    if seller_ff and seller_ff.funder:
        pay_to_funders.add(seller_ff.funder)
    pay_to_funded = set(seller_out) | {p for p, fs in payer_funders.items() if seller in fs}

    # High-fan-out filter on candidate funders (classifier thresholds).
    fac = set(facilitator_map())
    skip = {ZERO_ADDRESS, USDC_BASE, seller} | fac
    candidates = sorted(({f for fs in payer_funders.values() for f in fs} | pay_to_funders) - skip)
    nonces = rpc.batch([("eth_getTransactionCount", [f, "latest"]) for f in candidates], chunk_size=40, strict=True)
    funder_nonce = {f: _hex_or_int(n) for f, n in zip(candidates, nonces)}
    low_nonce = [f for f in candidates if funder_nonce[f] < HIGH_NONCE_FUNDER_CUTOFF]
    too_large: set[str] = set()
    recipients: dict[str, set[str]] = {}
    for i in range(0, len(low_nonce), TOPIC_BATCH):
        recipients.update(_outgoing_recipients(rpc, low_nonce[i : i + TOPIC_BATCH], w0, w1, too_large))

    # Raw per-funder facts only; the high-fan-out decision is made at score time.
    funder_facts: dict[str, dict[str, Any]] = {}
    for f in candidates:
        funded = {p for p, fs in payer_funders.items() if f in fs} | recipients.get(f, set())
        linked = f in pay_to_funders or f in pay_to_funded
        unrelated = unrelated_funded_payers(funded, payer_set if linked else set(), payer_set)
        funder_facts[f] = {
            "nonce": funder_nonce[f],
            "window_usdc_recipients": None if f in too_large else len(recipients.get(f, ())),
            "unrelated_funded": None if f in too_large else len(unrelated),
            "outgoing_logs_too_large": f in too_large,
        }
    custodial = high_fan_out_funders(funder_facts)

    report = {
        "schema": FUNDING_SCHEMA,
        "seller": seller,
        "reference_block": fetch.latest_block,
        "reference_ts": fetch.latest_ts,
        "window_start_block": w0,
        "lookback_days": lookback_days,
        "lookback_start_block": lookback_start_block,
        "payers": {
            p: {
                "first_active_block": first[p].first_active_block,
                "first_active_ts": first[p].first_active_ts,
                "older_than_lookback": first[p].older_than_lookback,
                "first_funder": first[p].funder,
                "first_funding_asset": first[p].asset,
                "funders": sorted(payer_funders[p]),
                "nonce": payer_nonce[p],
                "code": payer_code[p] if payer_code[p] in ("0x", "") or payer_code[p].startswith("0xef0100") else "contract",
            }
            for p in payers
        },
        "pay_to_funders": {seller: sorted(pay_to_funders)},
        "pay_to_funded": {seller: sorted(pay_to_funded)},
        "funders": dict(sorted(funder_facts.items())),
        "rpc_requests": getattr(rpc, "requests", 0) + getattr(archive, "requests", 0),
        "errors": errors,
    }
    _log(
        f"done: {sum(1 for p in payers if first[p].first_active_ts)} wallet ages, "
        f"{sum(1 for p in payers if first[p].older_than_lookback)} older than lookback, "
        f"{len(candidates)} candidate funders, {len(custodial)} high-fan-out",
        quiet,
    )
    return report


def funding_report_to_score_kwargs(report: dict[str, Any]) -> dict[str, Any]:
    """Turn a funding report into ``score_settlements`` keyword arguments."""
    if report.get("schema") != FUNDING_SCHEMA:
        raise ValueError(f"Unsupported funding report schema: {report.get('schema')!r}")
    payers: dict[str, dict[str, Any]] = report.get("payers", {})
    payer_funders = {p: set(v.get("funders") or []) for p, v in payers.items()}
    pay_to_funders = {k: set(v) for k, v in report.get("pay_to_funders", {}).items()}
    pay_to_funded = {k: set(v) for k, v in report.get("pay_to_funded", {}).items()}
    transfers: list[dict[str, str]] = []
    for p, fs in payer_funders.items():
        transfers.extend({"from": f, "to": p} for f in sorted(fs))
    for pt, recips in pay_to_funded.items():
        transfers.extend({"from": pt, "to": r} for r in sorted(recips))
    for pt, fs in pay_to_funders.items():
        transfers.extend({"from": f, "to": pt} for f in sorted(fs))
    return {
        "payer_funders": payer_funders,
        "pay_to_funders_map": pay_to_funders,
        "pay_to_funded_map": pay_to_funded,
        "wallet_codes": {p: _code_for_classifier(v.get("code")) for p, v in payers.items()},
        "non_x402_nonces": {p: int(v.get("nonce") or 0) for p, v in payers.items()},
        "wallet_first_seen_ts": {p: int(v["first_active_ts"]) for p, v in payers.items() if v.get("first_active_ts")},
        "wallet_age_censored": {p for p, v in payers.items() if v.get("older_than_lookback")},
        "custodial_or_router": set(high_fan_out_funders(report.get("funders", {}))),
        "extra_transfers": transfers,
    }


def high_fan_out_funders(funder_facts: dict[str, dict[str, Any]]) -> dict[str, str]:
    """The classifier's exchange/router filter applied to per-funder facts -> {funder: reason}.

    nonce >= 50,000; or > 500 USDC recipients in the window; or > 20 funded addresses unrelated to
    the seller; or outgoing logs too large for the RPC to return (itself a fan-out sign).
    """
    out: dict[str, str] = {}
    for f, v in funder_facts.items():
        nonce = int(v.get("nonce") or 0)
        recips = v.get("window_usdc_recipients")
        unrelated = v.get("unrelated_funded")
        if nonce >= HIGH_NONCE_FUNDER_CUTOFF:
            out[f] = f"nonce {nonce} >= {HIGH_NONCE_FUNDER_CUTOFF}"
        elif v.get("outgoing_logs_too_large"):
            out[f] = "outgoing USDC logs too large to fetch for the window"
        elif recips is not None and recips > MAX_PAYTO_OUTGOING_RECIPIENTS:
            out[f] = f"{recips} USDC recipients in window > {MAX_PAYTO_OUTGOING_RECIPIENTS}"
        elif unrelated is not None and unrelated > MAX_UNRELATED_FUNDER_FANOUT:
            out[f] = f"{unrelated} unrelated funded addresses > {MAX_UNRELATED_FUNDER_FANOUT}"
    return out


def _code_for_classifier(code: Any) -> str:
    """Report ``code`` ("0x", "0xef0100...", "contract") -> bytecode stand-in for classify_wallet_bytecode."""
    c = str(code or "0x").lower()
    if c in ("0x", "0x0"):
        return "0x"
    return c if c.startswith("0xef0100") else "0x01"


def load_funding_report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
