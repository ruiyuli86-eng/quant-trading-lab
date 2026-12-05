# polymarket-btc5m

Market discovery, guarded order transport and dry-run tooling for Polymarket's rolling **BTC 5-minute Up/Down** markets (市场发现 · 受保护的下单传输层 · 干跑工具).

## Modules

| File | Purpose |
| --- | --- |
| `polymarket_btc5m/config.py` | All configuration from env vars (host, signer/funder, per-order cap, stop file) |
| `polymarket_btc5m/market.py` | `btc-updown-5m-<ts>` window slug, Gamma lookup, tick/fee/book/neg-risk |
| `polymarket_btc5m/transport.py` | Type 3 (POLY_1271) order builder, exchange routing (v1 CTF / neg-risk / v2), signing hooks, L2 HMAC headers (only `POST/DELETE /order` allowed), cash-commitment cap |
| `polymarket_btc5m/safety.py` | Launch gates: STOP file, `POLY_ENABLE_LIVE`, wallet configured |
| `polymarket_btc5m/account.py` | Authenticated read-only calls (credentials from env) |
| `polymarket_btc5m/dry_run.py` | `python -m polymarket_btc5m.dry_run` → unsigned order + proof the post is blocked → `NO TRADE` |
| `tests/` | 11 tests incl. real EIP-712 signing with throw-away keys, gate checks, HMAC method-specificity, routing, mocked HTTP |

## Run

```bash
pip install -r requirements.txt
python -m pytest -q
python -m polymarket_btc5m.dry_run
```

The dry run only uses public endpoints and placeholder wallet addresses; it never signs and never posts.

## Safety model

A live write requires **all** of: no `STOP_LIVE` file · `POLY_ENABLE_LIVE=I_UNDERSTAND_THE_RISK` · `POLY_SIGNER_ADDRESS`/`POLY_FUNDER_ADDRESS` configured · caller passes `confirm_live=True` · cash commitment ≤ `POLY_MARKET_CAP_USDC`. Signing keys are never read from disk by this package; callers pass a key or a `sign_digest` callback (e.g. hardware/remote signer).

Not financial advice. Use at your own risk. Built with Grok / AI-assisted coding.
