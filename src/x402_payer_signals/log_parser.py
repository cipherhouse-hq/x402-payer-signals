"""EIP-3009 USDC log and transaction parser for Base mainnet x402 settlements."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

USDC_BASE = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"

# keccak256("AuthorizationUsed(address,bytes32)")
TOPIC_AUTHORIZATION_USED = (
    "0x98de503528ee59b575ef0c0a2576a82497bfc029a5685b209e9ec333479b10a5"
)
# keccak256("Transfer(address,address,uint256)")
TOPIC_TRANSFER = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)

# FiatTokenV2 EIP-3009 function selectors where first 3 ABI args are (address from, address to, uint256 value)
EIP3009_SELECTORS = {
    "0xe3ee160e": "transferWithAuthorization",       # (address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)
    "0xcf092995": "transferWithAuthorization_bytes", # (address,address,uint256,uint256,uint256,bytes32,bytes) - EIP-1271
    "0xef55bec6": "receiveWithAuthorization",        # (address,address,uint256,uint256,uint256,bytes32,uint8,bytes32,bytes32)
    "0x88b7ab63": "receiveWithAuthorization_bytes",  # (address,address,uint256,uint256,uint256,bytes32,bytes)
}


@dataclass(frozen=True)
class Settlement:
    tx_hash: str
    block_number: int
    timestamp: int
    payer: str
    pay_to: str
    amount_usdc: float
    facilitator: str = "Unknown"
    facilitator_address: str = ""
    method: str = "transferWithAuthorization"


def normalize_address(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) == 64:
        s = s[-40:]
    if len(s) != 40:
        return ""
    return "0x" + s


def parse_authorization_used_log(
    log: dict[str, Any],
    usdc_address: str = USDC_BASE,
) -> dict[str, Any] | None:
    """Extract tx_hash, block_number, optional block_timestamp, authorizer (payer), and nonce.

    Rejects logs emitted by any contract other than native Base USDC (`usdc_address`),
    including legacy USDbC and spoof token contracts.
    """
    if "address" in log:
        if normalize_address(log.get("address")) != normalize_address(usdc_address):
            return None
    topics = log.get("topics") or []
    if len(topics) < 3:
        return None
    if (topics[0] or "").lower() != TOPIC_AUTHORIZATION_USED:
        return None
    authorizer = normalize_address(topics[1])
    if not authorizer:
        return None
    block_raw = log.get("blockNumber", "0x0")
    block_number = int(block_raw, 16) if isinstance(block_raw, str) else int(block_raw)
    ts_raw = log.get("blockTimestamp")
    block_timestamp: int | None = None
    if ts_raw is not None:
        try:
            parsed_ts = int(ts_raw, 16) if isinstance(ts_raw, str) else int(ts_raw)
            if parsed_ts > 0:
                block_timestamp = parsed_ts
        except (TypeError, ValueError):
            block_timestamp = None
    return {
        "tx_hash": (log.get("transactionHash") or "").lower(),
        "block_number": block_number,
        "block_timestamp": block_timestamp,
        "authorizer": authorizer,
        "nonce": (topics[2] or "").lower(),
    }


def decode_eip3009_calldata(tx_input: str | None) -> tuple[str, str, str, float] | None:
    """Decode (method, payer, pay_to, amount_usdc) from direct USDC EIP-3009 calldata.

    Returns None if the selector is not a known EIP-3009 transfer/receive function or
    calldata is too short.
    """
    if not tx_input or not tx_input.startswith("0x"):
        return None
    selector = tx_input[:10].lower()
    method = EIP3009_SELECTORS.get(selector)
    if not method:
        return None
    hex_body = tx_input[10:]
    # Need at least 3 x 32-byte ABI words (from, to, value) = 192 hex chars
    if len(hex_body) < 192:
        return None
    payer = normalize_address(hex_body[0:64])
    pay_to = normalize_address(hex_body[64:128])
    raw_value = int(hex_body[128:192], 16)
    if not payer or not pay_to:
        return None
    return (method, payer, pay_to, raw_value / 1_000_000.0)


def extract_usdc_transfer_from_receipt(
    receipt: dict[str, Any],
    expected_payer: str,
    usdc_address: str = USDC_BASE,
) -> tuple[str, str, float] | None:
    """Fallback parser for proxy/batch txs: locate matching USDC Transfer(expected_payer, to, value)."""
    target_usdc = usdc_address.lower()
    target_payer = expected_payer.lower()
    for log in receipt.get("logs") or []:
        if (log.get("address") or "").lower() != target_usdc:
            continue
        topics = log.get("topics") or []
        if len(topics) < 3 or (topics[0] or "").lower() != TOPIC_TRANSFER:
            continue
        frm = normalize_address(topics[1])
        to = normalize_address(topics[2])
        if frm != target_payer or not to:
            continue
        data = log.get("data") or "0x0"
        val = int(data, 16) / 1_000_000.0
        return (frm, to, val)
    return None


def match_facilitator(
    tx_from: str | None,
    tx_to: str | None,
    facilitator_map: dict[str, str],
) -> tuple[str, str] | None:
    """Match a transaction submitter (tx.from) or router (tx.to) against known x402 facilitators."""
    frm = normalize_address(tx_from)
    if frm and frm in facilitator_map:
        return (facilitator_map[frm], frm)
    to = normalize_address(tx_to)
    if to and to in facilitator_map:
        return (facilitator_map[to], to)
    return None


def build_settlement_from_tx(
    auth_event: dict[str, Any],
    tx: dict[str, Any],
    timestamp: int,
    facilitator_map: dict[str, str] | None = None,
    receipt: dict[str, Any] | None = None,
    require_known_facilitator: bool = True,
) -> Settlement | None:
    """Combine AuthorizationUsed log, tx object, and optional receipt into a Settlement."""
    fmap = facilitator_map or {}
    matched = match_facilitator(tx.get("from"), tx.get("to"), fmap) if fmap else None
    if matched:
        facilitator_name, facilitator_addr = matched
    elif require_known_facilitator:
        return None
    else:
        tx_from = normalize_address(tx.get("from"))
        facilitator_name = "Unknown"
        facilitator_addr = tx_from

    decoded = decode_eip3009_calldata(tx.get("input"))
    if decoded and normalize_address(tx.get("to")) == USDC_BASE:
        method, payer, pay_to, amount_usdc = decoded
        if payer != auth_event["authorizer"]:
            return None
    elif receipt is not None:
        transfer = extract_usdc_transfer_from_receipt(receipt, auth_event["authorizer"])
        if not transfer:
            return None
        payer, pay_to, amount_usdc = transfer
        method = "proxy_eip3009"
    else:
        return None

    if amount_usdc <= 0:
        return None

    return Settlement(
        tx_hash=auth_event["tx_hash"],
        block_number=auth_event["block_number"],
        timestamp=timestamp,
        payer=payer,
        pay_to=pay_to,
        amount_usdc=round(amount_usdc, 6),
        facilitator=facilitator_name,
        facilitator_address=facilitator_addr,
        method=method,
    )


def deduplicate_settlements(settlements: Iterable[Settlement]) -> list[Settlement]:
    """Deduplicate by (tx_hash, payer, pay_to, amount_usdc) while preserving order."""
    seen: set[tuple[str, str, str, float]] = set()
    out: list[Settlement] = []
    for s in settlements:
        key = (s.tx_hash, s.payer, s.pay_to, s.amount_usdc)
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out
