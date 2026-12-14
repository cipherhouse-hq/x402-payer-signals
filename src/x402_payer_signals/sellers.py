"""Per-seller (payTo) aggregation and payer concentration metrics."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

ALL_CLASSES = ("operator_test", "human", "agent", "script", "insufficient_data")
DEFAULT_MIN_PAYERS = 5
DEFAULT_TOP_LIMIT = 25
TOP_N_PAYER_SHARE_NS = (3, 10)


def _get_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _format_iso_utc(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")


def compute_top_payer_stats(
    payer_settlement_counts: dict[str, int],
    total_settlements: int,
) -> tuple[str | None, int, float]:
    """Return (top_payer, top_payer_settlements, top_payer_share) for a seller.

    Deterministic tie-breaker: highest settlement count, then lexicographically
    smallest lowercase payer address.
    """
    if not payer_settlement_counts or total_settlements <= 0:
        return None, 0, 0.0
    top_payer, top_count = min(
        payer_settlement_counts.items(),
        key=lambda kv: (-kv[1], kv[0]),
    )
    return top_payer, top_count, round(top_count / total_settlements, 4)


def compute_top_n_payer_shares(
    payer_settlement_counts: dict[str, int],
    total_settlements: int,
    ns: tuple[int, ...] = TOP_N_PAYER_SHARE_NS,
) -> dict[str, float]:
    """Return {"top3_payer_share": x, "top10_payer_share": y} for a payTo or the whole sample.

    Same numerator unit and denominator as ``top_payer_share`` (settlements by the N busiest
    payers / all settlements), so top1 <= top3 <= top10 <= 1 always holds.
    """
    counts = sorted((int(c) for c in payer_settlement_counts.values()), reverse=True)
    out: dict[str, float] = {}
    for n in ns:
        if not counts or total_settlements <= 0:
            out[f"top{n}_payer_share"] = 0.0
        else:
            out[f"top{n}_payer_share"] = round(sum(counts[:n]) / total_settlements, 4)
    return out


def overall_payer_concentration(settlements: Iterable[Any]) -> dict[str, Any]:
    """Top-1/3/10 payer share of all sampled settlements (denominator = total settlements)."""
    counts: dict[str, int] = {}
    total = 0
    for s in settlements:
        payer = str(_get_field(s, "payer", "") or "").lower()
        if not payer:
            continue
        counts[payer] = counts.get(payer, 0) + 1
        total += 1
    _, top_count, top_share = compute_top_payer_stats(counts, total)
    return {
        "basis": "settlements",
        "top_payer_settlements": top_count,
        "top_payer_share": top_share,
        **compute_top_n_payer_shares(counts, total),
    }


def aggregate_sellers(
    settlements: Iterable[Any],
    class_by_payer: dict[str, str],
    directory: dict[str, dict[str, Any]] | None = None,
    min_payers: int = DEFAULT_MIN_PAYERS,
    limit: int | None = DEFAULT_TOP_LIMIT,
    shared_payto: dict[str, dict[str, Any]] | None = None,
    window_start_ts: int | None = None,
    window_end_ts: int | None = None,
) -> dict[str, Any]:
    """Aggregate settlement and payer-cohort metrics per seller (payTo address)."""
    dir_map = {k.lower(): v for k, v in (directory or {}).items()}
    shared_map = {k.lower(): v for k, v in (shared_payto or {}).items()}
    norm_classes = {k.lower(): v for k, v in class_by_payer.items()}

    buckets: dict[str, dict[str, Any]] = {}
    for s in settlements:
        pay_to = str(_get_field(s, "pay_to", "") or "").lower()
        payer = str(_get_field(s, "payer", "") or "").lower()
        if not pay_to or not payer:
            continue
        ts = int(_get_field(s, "timestamp", 0) or 0)
        if window_start_ts is not None and ts < window_start_ts:
            continue
        if window_end_ts is not None and ts > window_end_ts:
            continue
        amt = float(_get_field(s, "amount_usdc", 0.0) or 0.0)
        fac = str(_get_field(s, "facilitator", "Unknown") or "Unknown")

        b = buckets.get(pay_to)
        if b is None:
            b = {
                "pay_to": pay_to,
                "settlements": 0,
                "usdc_volume": 0.0,
                "payers": set(),
                "payer_settlement_counts": {},
                "facilitators": {},
                "first_seen_ts": ts,
                "last_seen_ts": ts,
            }
            buckets[pay_to] = b

        b["settlements"] += 1
        b["usdc_volume"] += amt
        b["payers"].add(payer)
        b["payer_settlement_counts"][payer] = b["payer_settlement_counts"].get(payer, 0) + 1
        b["facilitators"][fac] = b["facilitators"].get(fac, 0) + 1
        if ts < b["first_seen_ts"]:
            b["first_seen_ts"] = ts
        if ts > b["last_seen_ts"]:
            b["last_seen_ts"] = ts

    rows: list[dict[str, Any]] = []
    hidden_low_sample = 0
    identified_qualifying = 0

    for pay_to, b in buckets.items():
        distinct_payers = len(b["payers"])
        if distinct_payers < min_payers:
            hidden_low_sample += 1
            continue

        payer_counts = {c: 0 for c in ALL_CLASSES}
        for p in b["payers"]:
            cls = norm_classes.get(p, "insufficient_data")
            if cls not in payer_counts:
                cls = "insufficient_data"
            payer_counts[cls] += 1

        classified = (
            payer_counts["operator_test"]
            + payer_counts["human"]
            + payer_counts["agent"]
            + payer_counts["script"]
        )
        human_like = payer_counts["human"] + payer_counts["agent"]
        organic_share = round(human_like / classified, 4) if classified > 0 else None

        meta = dir_map.get(pay_to)
        if meta:
            identified_qualifying += 1

        top_payer, top_payer_settlements, top_payer_share = compute_top_payer_stats(
            b["payer_settlement_counts"],
            b["settlements"],
        )
        top_n_shares = compute_top_n_payer_shares(
            b["payer_settlement_counts"],
            b["settlements"],
        )

        rows.append({
            "pay_to": pay_to,
            "name": meta["name"] if meta else None,
            "url": meta["url"] if meta else None,
            "shared_payto": shared_map.get(pay_to),
            "settlements": b["settlements"],
            "usdc_volume": round(b["usdc_volume"], 4),
            "distinct_payers": distinct_payers,
            "classified_payers": classified,
            "payer_counts": payer_counts,
            "estimated_organic_share": organic_share,
            "top_payer": top_payer,
            "top_payer_settlements": top_payer_settlements,
            "top_payer_share": top_payer_share,
            **top_n_shares,
            "primary_facilitator": max(b["facilitators"].items(), key=lambda kv: kv[1])[0],
            "first_seen": _format_iso_utc(b["first_seen_ts"]),
            "last_seen": _format_iso_utc(b["last_seen_ts"]),
        })

    rows.sort(
        key=lambda r: (
            r["distinct_payers"],
            r["estimated_organic_share"] if r["estimated_organic_share"] is not None else -1.0,
            r["settlements"],
        ),
        reverse=True,
    )
    if limit is not None and limit > 0:
        rows = rows[:limit]

    return {
        "sellers": rows,
        "summary": {
            "observed_sellers": len(buckets),
            "qualifying_sellers": len(buckets) - hidden_low_sample,
            "hidden_low_sample_sellers": hidden_low_sample,
            "identified_qualifying_sellers": identified_qualifying,
            "min_payers": min_payers,
        },
    }
