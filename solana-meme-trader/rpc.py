"""Solana JSON-RPC helpers with fallback endpoints. Never logs secrets."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import requests

from amounts import PrecisionError, require_decimals

ROOT = Path(__file__).resolve().parent
SOL_DECIMALS = 1_000_000_000
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SOL_MINT = "So11111111111111111111111111111111111111112"
# Mint account: decimals is a u8 at offset 44 for both Token and Token-2022.
MINT_DECIMALS_OFFSET = 44


def load_config() -> dict:
    return json.loads((ROOT / "config.json").read_text())


def _rpc_urls() -> list[str]:
    return list(load_config().get("rpc_urls") or ["https://api.mainnet-beta.solana.com"])


class RpcError(RuntimeError):
    pass


def rpc(method: str, params: list, timeout: int = 20) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    errors: list[str] = []
    for url in _rpc_urls():
        try:
            r = requests.post(url, json=payload, timeout=timeout, headers={"Content-Type": "application/json"})
            data = r.json()
            if "error" in data:
                errors.append(f"{url}: {data['error']}")
                continue
            return data["result"]
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise RpcError(f"RPC {method} failed: {'; '.join(errors)}")


def get_sol_balance(pubkey: str) -> tuple[int, float]:
    result = rpc("getBalance", [pubkey, {"commitment": "confirmed"}])
    lamports = int(result["value"] if isinstance(result, dict) else result)
    return lamports, lamports / SOL_DECIMALS


def get_block_height(commitment: str = "confirmed") -> int:
    return int(rpc("getBlockHeight", [{"commitment": commitment}]))


def _decimals_from_parsed_mint(value: dict) -> int | None:
    data = value.get("data")
    if isinstance(data, dict):
        parsed = (data.get("parsed") or {}).get("info") or {}
        if parsed.get("decimals") is not None:
            return require_decimals(parsed["decimals"])
    return None


def _decimals_from_raw_mint(value: dict) -> int | None:
    import base64

    data = value.get("data")
    raw = None
    if isinstance(data, list) and data:
        raw = base64.b64decode(data[0])
    elif isinstance(data, str):
        raw = base64.b64decode(data)
    if raw and len(raw) > MINT_DECIMALS_OFFSET:
        return require_decimals(raw[MINT_DECIMALS_OFFSET])
    return None


def get_mint_decimals(mint: str) -> int:
    """Read decimals from the on-chain Mint account (Token or Token-2022).

    Raises RpcError / PrecisionError if the account is missing, not a mint,
    or decimals cannot be parsed. Never defaults to 0.
    """
    result = rpc(
        "getAccountInfo",
        [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}],
    )
    value = result.get("value") if isinstance(result, dict) else None
    if not value:
        raise RpcError(f"mint account not found: {mint}")
    owner = value.get("owner") or ""
    if owner not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
        raise RpcError(f"account is not a Token/Token-2022 mint: {mint} owner={owner}")
    try:
        parsed = _decimals_from_parsed_mint(value)
        if parsed is not None:
            return parsed
    except PrecisionError as e:
        raise RpcError(f"mint decimals invalid for {mint}: {e}") from e
    # Fallback: base64 mint layout
    raw_info = rpc(
        "getAccountInfo",
        [mint, {"encoding": "base64", "commitment": "confirmed"}],
    )
    raw_value = raw_info.get("value") if isinstance(raw_info, dict) else None
    if not raw_value:
        raise RpcError(f"mint account raw data missing: {mint}")
    try:
        raw_dec = _decimals_from_raw_mint(raw_value)
    except PrecisionError as e:
        raise RpcError(f"mint decimals invalid for {mint}: {e}") from e
    if raw_dec is None:
        raise RpcError(f"unable to read mint decimals for {mint}")
    return raw_dec


def get_token_balance_raw(owner: str, mint: str) -> tuple[int, int]:
    """Return (raw_amount, decimals) summed across token accounts for mint.

    Decimals always come from a known source (token amount field or mint
    account). Unknown decimals are an error, not 0.
    """
    total = 0
    decimals = None
    result = rpc(
        "getTokenAccountsByOwner",
        [
            owner,
            {"mint": mint},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ],
    )
    for acc in result.get("value") or []:
        info = (((acc.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        tok = info.get("tokenAmount") or {}
        total += int(tok.get("amount") or 0)
        if decimals is None and tok.get("decimals") is not None:
            decimals = require_decimals(tok["decimals"])
    if decimals is None:
        decimals = get_mint_decimals(mint)
    return total, decimals


def get_signature_status(signature: str) -> dict | None:
    """Return the status object, or None if the RPC has not seen the signature."""
    result = rpc(
        "getSignatureStatuses",
        [[signature], {"searchTransactionHistory": True}],
    )
    return (result.get("value") or [None])[0]


def classify_signature_status(status: dict | None) -> str:
    """Map an RPC status object to CONFIRMED / FAILED / UNKNOWN."""
    if not status:
        return "UNKNOWN"
    if status.get("err"):
        return "FAILED"
    if status.get("confirmationStatus") in ("confirmed", "finalized"):
        return "CONFIRMED"
    # processed but not yet confirmed — still in flight
    if status.get("confirmationStatus") == "processed" or status.get("slot"):
        return "SUBMITTED"
    return "UNKNOWN"


def confirm_signature_outcome(signature: str, timeout_s: int = 60) -> tuple[str, dict | None]:
    """Wait for confirmation. On timeout return ('UNKNOWN', last_status).

    Unlike confirm_signature, a timeout does *not* raise — callers must
    treat UNKNOWN as reconcile-only and must not resubmit.
    """
    start = time.time()
    last = None
    while time.time() - start < timeout_s:
        last = get_signature_status(signature)
        kind = classify_signature_status(last)
        if kind == "CONFIRMED":
            return "CONFIRMED", last
        if kind == "FAILED":
            return "FAILED", last
        time.sleep(2)
    return "UNKNOWN", last


def confirm_signature(signature: str, timeout_s: int = 60) -> dict:
    """Backwards-compatible helper: raise on failure or timeout."""
    kind, last = confirm_signature_outcome(signature, timeout_s=timeout_s)
    if kind == "CONFIRMED":
        return last or {}
    if kind == "FAILED":
        raise RpcError(f"tx failed: {(last or {}).get('err')} sig={signature}")
    raise RpcError(f"tx not confirmed in {timeout_s}s sig={signature} last={last}")


def get_transaction(signature: str, timeout: int = 30) -> dict | None:
    """Fetch a parsed transaction. Returns None if the RPC does not have it yet."""
    result = rpc(
        "getTransaction",
        [
            signature,
            {
                "encoding": "jsonParsed",
                "commitment": "confirmed",
                "maxSupportedTransactionVersion": 0,
            },
        ],
        timeout=timeout,
    )
    return result


def simulate_transaction(signed_b64: str, accounts: list[str] | None = None) -> dict:
    opts: dict[str, Any] = {
        "encoding": "base64",
        "commitment": "confirmed",
        "sigVerify": False,
        "replaceRecentBlockhash": True,
    }
    if accounts:
        opts["accounts"] = {"encoding": "jsonParsed", "addresses": list(accounts)}
    result = rpc("simulateTransaction", [signed_b64, opts], timeout=40)
    if not isinstance(result, dict):
        raise RpcError(f"simulateTransaction unexpected result: {result!r}")
    return result


def send_raw_transaction(signed_b64: str) -> str:
    result = rpc(
        "sendTransaction",
        [
            signed_b64,
            {
                "encoding": "base64",
                "skipPreflight": False,
                "preflightCommitment": "confirmed",
                "maxRetries": 3,
            },
        ],
        timeout=40,
    )
    if not isinstance(result, str) or not result:
        raise RpcError(f"sendTransaction unexpected result: {result!r}")
    return result


def _account_keys_from_tx(tx: dict) -> list[str]:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    keys: list[str] = []
    for k in msg.get("accountKeys") or []:
        if isinstance(k, str):
            keys.append(k)
        elif isinstance(k, dict):
            keys.append(k.get("pubkey") or k.get("publicKey") or "")
    loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
    for group in ("writable", "readonly"):
        for k in loaded.get(group) or []:
            if isinstance(k, str):
                keys.append(k)
            elif isinstance(k, dict):
                keys.append(k.get("pubkey") or "")
    return [k for k in keys if k]


def _ata_rent_delta(meta: dict, owner: str) -> int:
    """Lamports deposited into (+) or reclaimed from (-) the owner's token accounts.

    Creating an ATA locks rent; closing it returns rent. That is not swap cost.
    """
    pre = meta.get("preBalances") or []
    post = meta.get("postBalances") or []
    seen: set[int] = set()
    delta = 0
    for b in list(meta.get("postTokenBalances") or []) + list(meta.get("preTokenBalances") or []):
        if b.get("owner") != owner:
            continue
        idx = b.get("accountIndex")
        if idx is None or idx in seen:
            continue
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            continue
        if idx >= len(pre) or idx >= len(post):
            continue
        seen.add(idx)
        delta += int(post[idx]) - int(pre[idx])
    return delta


def _token_raw_for(balances: list | None, owner: str, mint: str) -> int:
    total = 0
    for b in balances or []:
        if b.get("owner") == owner and b.get("mint") == mint:
            amt = (b.get("uiTokenAmount") or {}).get("amount")
            total += int(amt or 0)
    return total


def parse_swap_settlement(tx: dict, owner: str, input_mint: str, output_mint: str) -> dict:
    """Derive actual fills from pre/post SOL and token balances. Never use a quote."""
    if not tx or not isinstance(tx, dict):
        raise RpcError("transaction payload missing")
    meta = tx.get("meta")
    if not meta:
        raise RpcError("transaction meta missing")
    if meta.get("err"):
        raise RpcError(f"transaction failed on-chain: {meta['err']}")
    keys = _account_keys_from_tx(tx)
    pre = meta.get("preBalances") or []
    post = meta.get("postBalances") or []
    fee = int(meta.get("fee") or 0)
    pre_sol = post_sol = None
    if owner in keys:
        i = keys.index(owner)
        if i < len(pre) and i < len(post):
            pre_sol = int(pre[i])
            post_sol = int(post[i])
    sol_delta = (post_sol - pre_sol) if (pre_sol is not None and post_sol is not None) else None

    pre_tok = meta.get("preTokenBalances") or []
    post_tok = meta.get("postTokenBalances") or []

    def mint_delta(mint: str) -> int | None:
        if mint == SOL_MINT:
            return sol_delta
        return _token_raw_for(post_tok, owner, mint) - _token_raw_for(pre_tok, owner, mint)

    in_delta = mint_delta(input_mint)
    out_delta = mint_delta(output_mint)
    ata_rent = _ata_rent_delta(meta, owner)

    # Input should decrease, output increase. Use absolute spent/received.
    # ATA rent is a recoverable deposit, not part of the swap cost / proceeds.
    if input_mint == SOL_MINT and sol_delta is not None:
        in_amount = max(0, (pre_sol or 0) - (post_sol or 0) - fee - ata_rent)
        if in_amount == 0 and in_delta is not None:
            in_amount = abs(in_delta) if in_delta < 0 else 0
    else:
        in_amount = abs(in_delta) if (in_delta is not None and in_delta < 0) else 0

    if output_mint == SOL_MINT and sol_delta is not None:
        # Gross swap out ≈ wallet delta + fee + rent deposited (or minus rent reclaimed).
        out_amount = max(0, (post_sol or 0) - (pre_sol or 0) + fee + ata_rent)
        net_sol_out = sol_delta
    else:
        out_amount = out_delta if (out_delta is not None and out_delta > 0) else 0
        net_sol_out = sol_delta

    return {
        "fee_lamports": fee,
        "ata_rent_lamports": ata_rent,
        "pre_sol_lamports": pre_sol,
        "post_sol_lamports": post_sol,
        "sol_delta_lamports": sol_delta,
        "input_mint": input_mint,
        "output_mint": output_mint,
        "input_delta_raw": in_delta,
        "output_delta_raw": out_delta,
        "in_amount_raw": int(in_amount or 0),
        "out_amount_raw": int(out_amount or 0),
        "net_sol_delta_lamports": net_sol_out,
        "err": None,
        "slot": tx.get("slot"),
        "block_time": tx.get("blockTime"),
    }
