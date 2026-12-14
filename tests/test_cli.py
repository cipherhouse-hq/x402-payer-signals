"""CLI smoke tests on the bundled Base sample and synthetic CSV input."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from x402_payer_signals.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_JSONL = REPO_ROOT / "examples" / "base_sample_settlements.jsonl"
SAMPLE_FUNDING = REPO_ROOT / "examples" / "base_sample_funding.json"
SAMPLE_SUMMARY = REPO_ROOT / "examples" / "base_sample_summary.json"
ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")


def test_cli_score_bundled_sample_jsonl(capsys):
    assert SAMPLE_JSONL.exists()
    rc = main(["score", str(SAMPLE_JSONL), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total_settlements"] > 0
    assert out["total_payers"] > 0
    assert "Estimated organic share" in out["summary"]
    assert "not proof" in out["disclaimer"].lower()
    assert out["payer_concentration"]["basis"] == "settlements"


def test_cli_score_csv(tmp_path: Path, capsys):
    csv_path = tmp_path / "sample.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "tx_hash",
                "block_number",
                "timestamp",
                "payer",
                "pay_to",
                "amount_usdc",
                "facilitator",
                "method",
            ],
        )
        writer.writeheader()
        for i in range(5):
            writer.writerow({
                "tx_hash": f"0x{i:064x}",
                "block_number": 66700000 + i,
                "timestamp": 1795000000 + i * 300,
                "payer": "0x" + "1" * 40,
                "pay_to": "0x" + "a" * 40,
                "amount_usdc": 0.01,
                "facilitator": "Coinbase CDP",
                "method": "transferWithAuthorization",
            })

    rc = main(["score", str(csv_path)])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "Estimated organic share" in stdout
    assert "identical_amounts" in stdout


def test_committed_summary_matches_cli_and_has_no_addresses(capsys):
    """The published example must be reproducible and carry no per-wallet output."""
    rc = main(["score", str(SAMPLE_JSONL), "--funding", str(SAMPLE_FUNDING), "--aggregate"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    committed = json.loads(SAMPLE_SUMMARY.read_text(encoding="utf-8"))
    assert out == committed
    assert not ADDR_RE.search(SAMPLE_SUMMARY.read_text(encoding="utf-8"))
    assert out["signals"]["wallet_age"]["checked_wallets"] > 0


def test_no_committed_file_labels_an_address():
    """Raw inputs may hold addresses; no committed file may attach a class or verdict to one."""
    labels = ("operator_test", "\"script\"", "\"human\"", "\"agent\"", "young_wallets", "confound", "custodial")
    for path in (REPO_ROOT / "examples").iterdir():
        text = path.read_text(encoding="utf-8")
        if ADDR_RE.search(text):
            assert not any(label in text for label in labels), path.name
