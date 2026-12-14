"""Bundled public registries: x402 facilitator addresses and shared multi-agent payTo addresses.

Both files are copied from the x402-traffic-classifier engine this package was extracted from.
Facilitator addresses come from the open-source Merit-Systems/x402scan registry; see the
``methodology`` and ``source_url`` fields inside ``data/facilitators.json``.
"""
from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any


def _load_json(name: str) -> dict[str, Any]:
    try:
        text = resources.files("x402_payer_signals").joinpath("data", name).read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return {}
    data = json.loads(text)
    return data if isinstance(data, dict) else {}


@lru_cache(maxsize=1)
def facilitator_map() -> dict[str, str]:
    """Lowercase facilitator address -> facilitator name (e.g. ``Coinbase CDP``)."""
    out: dict[str, str] = {}
    for fac in _load_json("facilitators.json").get("facilitators", []):
        name = str(fac.get("name") or fac.get("id") or "Unknown")
        for addr in fac.get("addresses", []):
            a = str(addr).strip().lower()
            if a:
                out[a] = name
    return out


@lru_cache(maxsize=1)
def shared_payto_addresses() -> frozenset[str]:
    """Known shared multi-agent receiving (payTo) addresses, lowercase."""
    entries = _load_json("shared_payto.json").get("addresses", [])
    return frozenset(
        str(e.get("address") or "").strip().lower()
        for e in entries
        if isinstance(e, dict) and e.get("address")
    )
