# Contributing

Contributions are welcome. Keep changes focused, typed, and covered by tests.

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -v
```

## Guidelines

1. Every signal function must be pure, deterministic, and typed.
2. Never treat a custodial, exchange, bridge, or facilitator-treasury common funder as proof of wash trading or operator testing.
3. Document false positives and known limits for any new heuristic in `docs/method.md`.
4. Do not commit private keys, API tokens, or per-wallet real-world identity claims.
