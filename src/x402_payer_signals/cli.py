"""CLI for x402-payer-signals: ``x402-signals score`` and ``x402-signals fetch``."""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .funding_lookup import (
    DEFAULT_LOOKBACK_DAYS,
    default_cache_path,
    load_funding_report,
    make_archive_client,
    lookup_funding,
)
from .rpc import RpcClient, fetch_seller_window, get_configured_rpcs
from .signals import score_settlements, score_settlements_with_funding


def load_settlements_file(path: Path) -> list[dict[str, Any]]:
    """Load settlements from JSONL, JSON array, or CSV."""
    if not path.exists():
        raise FileNotFoundError(f"Input file not found: {path}")
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8")

    if suffix == ".csv":
        rows: list[dict[str, Any]] = []
        reader = csv.DictReader(text.splitlines())
        for row in reader:
            rows.append({
                "tx_hash": row.get("tx_hash", ""),
                "block_number": int(row.get("block_number") or 0),
                "timestamp": int(row.get("timestamp") or 0),
                "payer": row.get("payer", ""),
                "pay_to": row.get("pay_to", ""),
                "amount_usdc": float(row.get("amount_usdc") or 0.0),
                "facilitator": row.get("facilitator") or "Unknown",
                "facilitator_address": row.get("facilitator_address") or "",
                "method": row.get("method") or "transferWithAuthorization",
            })
        return rows

    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        data = json.loads(stripped)
        if not isinstance(data, list):
            raise ValueError("JSON input must be a list of settlement objects")
        return data

    # Default: JSONL
    rows = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def _format_score_text(result: Any) -> str:
    agg = result.to_aggregate_dict()
    sig = agg["signals"]
    conc = sig["payer_concentration"]
    counts = result.payer_counts
    wa = sig["wallet_age"]
    cf = sig["common_funder"]
    lines = [
        result.summary,
        f"Settlements: {result.total_settlements} | Payers: {result.total_payers} "
        f"(classified: {result.classified_payers}, insufficient_data: {result.insufficient_data_payers})",
        f"Payer breakdown: human={counts['human']}, agent={counts['agent']}, "
        f"script={counts['script']}, operator_test={counts['operator_test']}",
        f"Concentration (settlements): top1={conc['top_payer_share']:.1%}, "
        f"top3={conc['top3_payer_share']:.1%}, top10={conc['top10_payer_share']:.1%}",
        f"Cadence: {sig['cadence_regularity']['mechanical_cadence_payers']} mechanical, "
        f"{sig['cadence_regularity']['near_constant_cadence_payers']} near-constant | "
        f"Identical amounts: {sig['identical_amounts']['payers']} payers | "
        f"Circular flows: {sig['circular_flow']['cycles']}",
        f"Common funder: {cf['shared_funder_clusters']} shared-funder clusters "
        f"({cf['payers_in_shared_funder_clusters']} payers), {cf['operator_test_matches']} operator-test matches",
    ]
    if wa["checked_wallets"]:
        med = f"{wa['median_age_days']:.1f} d" if wa["median_age_days"] is not None else "n/a"
        lines.append(
            f"Wallet age: {wa['checked_wallets']} checked, {wa['young_wallets']} younger than "
            f"{wa['young_threshold_days']:g} d, {wa['older_than_lookback']} older than lookback, median {med}"
        )
    else:
        lines.append("Wallet age: not checked (no funding data; use fetch, or score --funding FILE)")
    conf = sig["funder_confound"]
    kinds = ", ".join(f"{k}={v}" for k, v in conf["by_kind"].items()) or "none"
    lines.append(f"Funder confounds (annotation only, never a verdict): {conf['confounded_payers']} payers ({kinds})")
    lines.append(f"Signals fired: {', '.join(result.signals_fired) if result.signals_fired else 'none'}")
    lines.append(f"Note: {result.disclaimer}")
    return "\n".join(lines)


def _emit(result: Any, as_json: bool, aggregate: bool, output: Path | None) -> None:
    data = result.to_aggregate_dict() if aggregate else result.to_dict()
    payload = json.dumps(data, indent=2)
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(payload + "\n", encoding="utf-8")
    print(payload if as_json else _format_score_text(result))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="x402-signals",
        description="Heuristic onchain signals for estimating organic vs manufactured x402 payment activity.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_output_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON instead of the text summary")
        p.add_argument(
            "--aggregate",
            action="store_true",
            help="JSON with counts and shares only (no wallet addresses); use this for anything you publish",
        )
        p.add_argument("--output", type=Path, default=None, help="Also write the JSON result to this file")
        p.add_argument(
            "--covered-hours",
            type=int,
            default=None,
            help="UTC hours the sample window covers, for the hour-of-day rule (default 24; fetch uses its window)",
        )

    p_score = sub.add_parser("score", help="Score a settlements JSONL, JSON or CSV file.")
    p_score.add_argument("input_file", type=Path, help="Path to settlements.jsonl, .json, or .csv")
    p_score.add_argument(
        "--funding",
        type=Path,
        default=None,
        help="Funding report written by 'fetch --funding-out' (enables common funder, wallet age, confounds)",
    )
    add_output_flags(p_score)

    p_fetch = sub.add_parser("fetch", help="Fetch Base mainnet x402 settlements for a seller payTo address.")
    p_fetch.add_argument("--seller", required=True, help="Seller payTo address (0x...)")
    p_fetch.add_argument("--days", type=float, default=1.0, help="Lookback window in days (default: 1.0)")
    p_fetch.add_argument("--rpc-url", default=None, help="Base RPC URL(s), comma-separated (or X402_BASE_RPC_URL)")
    p_fetch.add_argument(
        "--archive-rpc-url",
        default=None,
        help="Archive-capable Base RPC for wallet age (or X402_BASE_ARCHIVE_RPC_URL; default https://mainnet.base.org)",
    )
    p_fetch.add_argument("--out", type=Path, default=None, help="Write fetched settlements to JSONL file")
    p_fetch.add_argument("--funding-out", type=Path, default=None, help="Write the funding report (JSON) here")
    p_fetch.add_argument("--no-funding", action="store_true", help="Skip funder / wallet-age lookups")
    p_fetch.add_argument(
        "--lookback-days",
        type=float,
        default=DEFAULT_LOOKBACK_DAYS,
        help=f"How far back to search for each payer's first funding (default {DEFAULT_LOOKBACK_DAYS:g})",
    )
    p_fetch.add_argument("--cache", type=Path, default=None, help="First-funding cache file (default ~/.cache/x402-payer-signals)")
    p_fetch.add_argument("--no-cache", action="store_true", help="Do not read or write the first-funding cache")
    p_fetch.add_argument("--max-rps", type=float, default=8.0, help="Max RPC requests per second per endpoint group")
    p_fetch.add_argument("--include-all-usdc", action="store_true", help="Include non-EIP-3009 USDC transfers")
    p_fetch.add_argument(
        "--any-submitter",
        action="store_true",
        help="Keep EIP-3009 transfers not submitted by a registered x402 facilitator",
    )
    p_fetch.add_argument("--score", action="store_true", help="Also score the fetched settlements")
    add_output_flags(p_fetch)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "score":
        rows = load_settlements_file(args.input_file)
        kwargs: dict[str, Any] = {}
        if args.covered_hours:
            kwargs["covered_utc_hours"] = args.covered_hours
        if args.funding:
            result = score_settlements_with_funding(rows, load_funding_report(args.funding), **kwargs)
        else:
            result = score_settlements(rows, **kwargs)
        _emit(result, args.as_json or args.aggregate, args.aggregate, args.output)
        return 0

    if args.command == "fetch":
        rpc = RpcClient(urls=get_configured_rpcs(args.rpc_url), max_rps=args.max_rps)
        fetched = fetch_seller_window(
            seller=args.seller,
            days=args.days,
            eip3009_only=not args.include_all_usdc,
            require_known_facilitator=not args.any_submitter,
            rpc=rpc,
        )
        settlements = fetched.settlements
        print(
            f"Fetched {len(settlements)} settlements from {len({s.payer for s in settlements})} payers "
            f"(blocks {fetched.window_start_block}-{fetched.latest_block}; "
            f"{fetched.unmatched_eip3009_txs} EIP-3009 txs skipped: submitter not in facilitator registry; "
            f"{fetched.missing_receipts} transfers skipped: receipt unavailable)",
            file=sys.stderr,
        )
        lines = [json.dumps(asdict(s)) for s in settlements]
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
            print(f"Wrote {len(settlements)} settlements to {args.out}", file=sys.stderr)
        elif not args.score:
            for line in lines:
                print(line)

        report = None
        if not args.no_funding and settlements:
            archive = make_archive_client(args.archive_rpc_url)
            cache = None if args.no_cache else (args.cache or default_cache_path())
            report = lookup_funding(fetched, rpc, archive, lookback_days=args.lookback_days, cache_path=cache)
            if args.funding_out:
                args.funding_out.parent.mkdir(parents=True, exist_ok=True)
                args.funding_out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8")
                print(f"Wrote funding report to {args.funding_out}", file=sys.stderr)

        if args.score:
            hours = args.covered_hours or max(1, min(24, math.ceil(args.days * 24)))
            if report is not None:
                result = score_settlements_with_funding(settlements, report, covered_utc_hours=hours)
            else:
                result = score_settlements(settlements, covered_utc_hours=hours)
            _emit(result, args.as_json or args.aggregate, args.aggregate, args.output)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
