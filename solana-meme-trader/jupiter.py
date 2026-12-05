"""Jupiter Swap v2 (order/execute) with v1 quote/swap + RPC fallback.

Only public keys, amounts, signatures and quotes are logged — never secrets.

Submit-once rule: after a transaction is SUBMITTED (or status is UNKNOWN),
this module will not build or send a second transaction. v1 fallback is
allowed only when the v2 *build* failed before any submit attempt.
Fills always come from on-chain balances / getTransaction, never from a quote.
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any, Callable

import requests
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

import rpc
import tx_journal
import tx_safety
from amounts import PrecisionError, lamports_to_sol, require_decimals, raw_to_ui

ROOT = Path(__file__).resolve().parent
HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "meme-trader/1.0",
}
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

CREATED = tx_journal.CREATED
SIGNED = tx_journal.SIGNED
SUBMITTED = tx_journal.SUBMITTED
CONFIRMED = tx_journal.CONFIRMED
FAILED = tx_journal.FAILED
UNKNOWN = tx_journal.UNKNOWN
RECONCILED = tx_journal.RECONCILED


def _cfg() -> dict:
    return json.loads((ROOT / "config.json").read_text())


def _jup() -> dict:
    return _cfg().get("jupiter") or {}


class JupiterError(RuntimeError):
    pass


class QuoteExpired(JupiterError):
    pass


def _get(urls: list[str], params: dict, timeout: int = 25) -> tuple[dict, str, float]:
    errors: list[str] = []
    for url in urls:
        start = time.time()
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
            elapsed = time.time() - start
            if r.status_code != 200:
                errors.append(f"{url} HTTP {r.status_code}: {r.text[:200]}")
                continue
            data = r.json()
            if not isinstance(data, dict):
                errors.append(f"{url}: non-object response")
                continue
            if data.get("error") and not data.get("outAmount"):
                errors.append(f"{url}: {data.get('error')}")
                continue
            return data, url, elapsed
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise JupiterError("quote failed: " + " | ".join(errors))


def _post(urls: list[str], body: dict, timeout: int = 40) -> tuple[dict, str]:
    errors: list[str] = []
    for url in urls:
        try:
            r = requests.post(url, json=body, headers=HEADERS, timeout=timeout)
            try:
                data = r.json()
            except Exception:
                errors.append(f"{url} HTTP {r.status_code}: {r.text[:200]}")
                continue
            if r.status_code >= 400 and not isinstance(data, dict):
                errors.append(f"{url} HTTP {r.status_code}")
                continue
            return data, url
        except Exception as e:
            errors.append(f"{url}: {e}")
    raise JupiterError("post failed: " + " | ".join(errors))


def quote(
    input_mint: str,
    output_mint: str,
    amount: int,
    slippage_bps: int | None = None,
) -> dict:
    """Read-only quote. Tries Swap v2 /order (no taker), then Swap v1 /quote.

    Quotes are estimates only and must never be recorded as a fill.
    """
    cfg = _cfg()
    slippage_bps = int(slippage_bps if slippage_bps is not None else cfg.get("max_slippage_bps", 500))
    jup = _jup()
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": int(amount),
        "slippageBps": slippage_bps,
    }
    data, url, elapsed = _get(list(jup.get("order_urls") or []), params)
    if data.get("outAmount"):
        data["_endpoint"] = url
        data["_elapsed"] = elapsed
        data["_api"] = "v2_order"
        return data
    data, url, elapsed = _get(list(jup.get("quote_urls") or []), params)
    if not data.get("outAmount"):
        raise JupiterError(f"no outAmount from {url}")
    data["_endpoint"] = url
    data["_elapsed"] = elapsed
    data["_api"] = "v1_quote"
    return data


def quote_sol_to_usdc(sol_amount: float = 0.1, slippage_bps: int = 500) -> dict:
    amount = int(round(sol_amount * 1_000_000_000))
    return quote(SOL_MINT, USDC_MINT, amount, slippage_bps)


def sign_versioned_tx_b64(kp: Keypair, tx_b64: str) -> str:
    """Partial-sign a Jupiter VersionedTransaction. Never logs key material.

    Sign the versioned message bytes (v0 prefix included). Signing raw
    ``bytes(msg)`` produces an invalid signature and Jupiter returns
    ``Invalid signature for transaction``. Preserve any other signature
    slots so a co-signer / fee-payer can still fill them later.
    """
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    sig = kp.sign_message(bytes(to_bytes_versioned(msg)))
    sigs = list(tx.signatures)
    keys = list(msg.account_keys)
    try:
        idx = keys.index(kp.pubkey())
    except ValueError as e:
        raise JupiterError("wallet pubkey is not a signer on this swap transaction") from e
    if idx >= len(sigs):
        raise JupiterError("signer index exceeds signature slots on this swap transaction")
    sigs[idx] = sig
    signed = VersionedTransaction.populate(msg, sigs)
    return base64.b64encode(bytes(signed)).decode()


def signature_from_signed_tx_b64(signed_b64: str) -> str:
    """Extract the first signature from an already-signed VersionedTransaction.

    This is the canonical on-chain id and must be persisted before broadcast
    so a lost submit response can still be looked up. An empty / default
    signature is rejected — the caller must not submit such a transaction.
    """
    from solders.signature import Signature

    if not signed_b64:
        raise JupiterError("signed transaction missing")
    try:
        tx = VersionedTransaction.from_bytes(base64.b64decode(signed_b64))
    except Exception as e:
        raise JupiterError(f"cannot decode signed transaction: {e}") from e
    sigs = list(tx.signatures)
    if not sigs:
        raise JupiterError("signed transaction has no signature slots")
    sig = sigs[0]
    if sig == Signature.default() or bytes(sig) == (b"\x00" * 64):
        raise JupiterError("signed transaction signature is empty")
    return str(sig)


def assert_quote_fresh(last_valid_block_height, get_height: Callable[[], int] | None = None) -> None:
    if last_valid_block_height is None or last_valid_block_height == "":
        return
    try:
        lv = int(last_valid_block_height)
    except (TypeError, ValueError) as e:
        raise QuoteExpired(f"invalid lastValidBlockHeight: {last_valid_block_height!r}") from e
    fn = get_height or rpc.get_block_height
    current = int(fn())
    if current >= lv:
        raise QuoteExpired(f"quote expired: blockHeight {current} >= lastValidBlockHeight {lv}")


def _default_journal(dry_run: bool = False) -> tx_journal.Journal:
    name = "tx_journal.dry.json" if dry_run else "tx_journal.json"
    return tx_journal.Journal(ROOT / name)


def _reconcile_fill(
    signature: str,
    owner: str,
    input_mint: str,
    output_mint: str,
    pre_balances: dict | None = None,
) -> dict:
    """Compute fill from getTransaction plus optional pre/post wallet balances."""
    tx = rpc.get_transaction(signature)
    if not tx:
        raise JupiterError(f"getTransaction returned empty for sig={signature}")
    settlement = rpc.parse_swap_settlement(tx, owner, input_mint, output_mint)
    # Prefer token account delta for SPL mints; if 0, fall back to observed wallet balances.
    if pre_balances:
        if output_mint != SOL_MINT and not settlement["out_amount_raw"]:
            post_raw, _ = rpc.get_token_balance_raw(owner, output_mint)
            pre_raw = int(pre_balances.get("out_raw") or 0)
            settlement["out_amount_raw"] = max(0, post_raw - pre_raw)
            settlement["out_amount_source"] = "wallet_balance_delta"
        if input_mint != SOL_MINT and not settlement["in_amount_raw"]:
            post_raw, _ = rpc.get_token_balance_raw(owner, input_mint)
            pre_raw = int(pre_balances.get("in_raw") or 0)
            settlement["in_amount_raw"] = max(0, pre_raw - post_raw)
            settlement["in_amount_source"] = "wallet_balance_delta"
        if input_mint == SOL_MINT and pre_balances.get("sol_lamports") is not None:
            post_sol, _ = rpc.get_sol_balance(owner)
            # informational; settlement already has sol_delta
            settlement["wallet_sol_delta_lamports"] = post_sol - int(pre_balances["sol_lamports"])
    if settlement["out_amount_raw"] <= 0 and output_mint != SOL_MINT:
        # last resort: current token balance if we had none before
        raw, _d = rpc.get_token_balance_raw(owner, output_mint)
        pre_raw = int((pre_balances or {}).get("out_raw") or 0)
        if raw > pre_raw:
            settlement["out_amount_raw"] = raw - pre_raw
            settlement["out_amount_source"] = "wallet_balance_after"
    return settlement


def resume_intent(
    journal: tx_journal.Journal,
    intent_id: str,
    owner: str,
    input_mint: str,
    output_mint: str,
    confirm_timeout_s: int | None = None,
    pre_balances: dict | None = None,
) -> dict:
    """Resume confirm + reconcile for an already-submitted intent. Never resubmits."""
    row = journal.get_by_intent(intent_id)
    if not row:
        raise JupiterError(f"intent not found: {intent_id}")
    sig = row.get("signature")
    status = row.get("status")
    if status == RECONCILED and row.get("in_amount_raw") is not None:
        return _row_to_result(row)
    if not sig:
        if status in (SUBMITTED, UNKNOWN, SIGNED):
            journal.update(intent_id, UNKNOWN, error="no signature persisted; lock position, do not resubmit", locked=True)
            raise tx_journal.TxUnknownError(None, intent_id, "submitted or unknown without signature; reconcile only, do not resubmit")
        raise JupiterError(f"cannot resume intent {intent_id} in status {status} without signature")
    cfg = _cfg()
    timeout = int(confirm_timeout_s if confirm_timeout_s is not None else cfg.get("tx_confirm_timeout_seconds") or 60)
    if status in (SIGNED, SUBMITTED, UNKNOWN):
        kind, last = rpc.confirm_signature_outcome(sig, timeout_s=timeout)
        if kind == UNKNOWN:
            journal.update(intent_id, UNKNOWN, error="confirmation timeout; awaiting reconcile")
            raise tx_journal.TxUnknownError(sig, intent_id)
        if kind == FAILED:
            err = (last or {}).get("err")
            journal.update(intent_id, FAILED, error=str(err))
            raise JupiterError(f"tx failed on-chain sig={sig} err={err}")
        journal.update(intent_id, CONFIRMED)
    settlement = _reconcile_fill(sig, owner, input_mint, output_mint, pre_balances=pre_balances)
    journal.update(
        intent_id,
        RECONCILED,
        in_amount_raw=settlement["in_amount_raw"],
        out_amount_raw=settlement["out_amount_raw"],
        fee_lamports=settlement["fee_lamports"],
        settlement=settlement,
    )
    row = journal.get_by_intent(intent_id)
    return _row_to_result(row, settlement=settlement)


def _row_to_result(row: dict, settlement: dict | None = None) -> dict:
    settlement = settlement or row.get("settlement") or {}
    return {
        "api": row.get("api"),
        "endpoint": row.get("endpoint"),
        "order_endpoint": row.get("order_endpoint"),
        "signature": row.get("signature"),
        "in_amount": int(row.get("in_amount_raw") or settlement.get("in_amount_raw") or 0),
        "out_amount": int(row.get("out_amount_raw") or settlement.get("out_amount_raw") or 0),
        "fee_lamports": row.get("fee_lamports") or settlement.get("fee_lamports"),
        "router": row.get("router"),
        "request_id": row.get("request_id"),
        "status": row.get("status"),
        "intent_id": row.get("intent_id"),
        "settlement": settlement,
        "raw": {"source": "on_chain"},
    }


def _build_v2(kp: Keypair, input_mint: str, output_mint: str, amount: int, slippage_bps: int) -> dict:
    jup = _jup()
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": int(amount),
        "slippageBps": slippage_bps,
        "taker": str(kp.pubkey()),
    }
    order, order_url, _elapsed = _get(list(jup.get("order_urls") or []), params)
    tx_b64 = order.get("transaction") or ""
    request_id = order.get("requestId")
    if not tx_b64 or not request_id:
        raise JupiterError(
            f"v2 order missing transaction/requestId from {order_url}: "
            f"errorCode={order.get('errorCode')} error={order.get('error')}"
        )
    return {
        "api": "v2_order_execute",
        "tx_b64": tx_b64,
        "request_id": request_id,
        "order": order,
        "order_endpoint": order_url,
        "last_valid_block_height": order.get("lastValidBlockHeight"),
        "quoted_in": order.get("inAmount") or amount,
        "quoted_out": order.get("outAmount"),
        "router": order.get("router"),
    }


def _build_v1(kp: Keypair, input_mint: str, output_mint: str, amount: int, slippage_bps: int, priority_fee: int) -> dict:
    jup = _jup()
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": int(amount),
        "slippageBps": slippage_bps,
    }
    q, quote_url, _elapsed = _get(list(jup.get("quote_urls") or []), params)
    if not q.get("outAmount"):
        raise JupiterError(f"v1 quote missing outAmount from {quote_url}")
    body = {
        "userPublicKey": str(kp.pubkey()),
        "quoteResponse": {k: v for k, v in q.items() if not str(k).startswith("_")},
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": int(priority_fee),
    }
    data, swap_url = _post(list(jup.get("swap_urls") or []), body)
    tx_b64 = data.get("swapTransaction") or ""
    if not tx_b64:
        raise JupiterError(f"v1 swap missing swapTransaction from {swap_url}: keys={list(data)[:8]}")
    return {
        "api": "v1_quote_swap_rpc",  # gitleaks:allow (base64 tx field name, not a secret)
        "tx_b64": tx_b64,
        "request_id": None,
        "order": q,
        "order_endpoint": quote_url,
        "endpoint": swap_url,
        "last_valid_block_height": data.get("lastValidBlockHeight") or q.get("lastValidBlockHeight"),
        "quoted_in": q.get("inAmount") or amount,
        "quoted_out": q.get("outAmount"),
        "router": "metis",
        "priority_fee": priority_fee,
    }


def _submit_v2(signed_b64: str, request_id: str, last_valid_block_height=None) -> str:
    exec_body: dict[str, Any] = {"signedTransaction": signed_b64, "requestId": request_id}
    if last_valid_block_height:
        exec_body["lastValidBlockHeight"] = str(last_valid_block_height)
    result, exec_url = _post(list(_jup().get("execute_urls") or []), exec_body)
    sig = result.get("signature") or result.get("txid") or ""
    # If we have a signature, the tx may already be in flight even when status != success.
    if sig:
        return sig
    status = (result.get("status") or "").lower()
    code = result.get("code", -1)
    if status != "success" and code != 0:
        raise JupiterError(f"v2 execute failed via {exec_url} (no signature): {result}")
    raise JupiterError(f"v2 execute missing signature via {exec_url}: {result}")


def swap(
    kp: Keypair,
    input_mint: str,
    output_mint: str,
    amount: int,
    slippage_bps: int | None = None,
    priority_fee_lamports: int | None = None,
    intent_id: str | None = None,
    journal: tx_journal.Journal | None = None,
    dry_run: bool = False,
    skip_simulate: bool = False,
    confirm_timeout_s: int | None = None,
    get_block_height: Callable[[], int] | None = None,
    simulate_fn: Callable[[str], dict] | None = None,
    pre_sol_lamports: int | None = None,
) -> dict:
    """Build, sign, simulate, submit once, confirm, and reconcile on-chain fills.

    `intent_id` is required for idempotency. If this intent was already
    SUBMITTED / UNKNOWN / CONFIRMED / RECONCILED, we resume confirmation
    and never send a second transaction.
    """
    cfg = _cfg()
    slippage_bps = int(slippage_bps if slippage_bps is not None else cfg.get("max_slippage_bps", 500))
    priority_fee = int(
        priority_fee_lamports if priority_fee_lamports is not None else cfg.get("priority_fee_lamports", 100000)
    )
    amount = int(amount)
    if amount <= 0:
        raise JupiterError("swap amount must be positive")
    if dry_run:
        raise JupiterError("swap() must not be called for dry-run; use quote() only")
    if not intent_id:
        raise JupiterError("intent_id is required so swaps can be made idempotent")

    journal = journal or _default_journal(False)
    owner = str(kp.pubkey())
    can, existing, why = journal.can_submit(intent_id)
    if not can:
        if existing and existing.get("status") in tx_journal.RESUME_STATES:
            return resume_intent(
                journal,
                intent_id,
                owner,
                input_mint,
                output_mint,
                confirm_timeout_s=confirm_timeout_s,
            )
        raise tx_journal.DuplicateIntentError(intent_id, existing or {})
    if existing and why == "signed_ready" and existing.get("signature"):
        # Already signed and persisted. Confirm the same signature; never build a replacement.
        return resume_intent(
            journal,
            intent_id,
            owner,
            input_mint,
            output_mint,
            confirm_timeout_s=confirm_timeout_s,
        )

    # create() also reuses a pre-submit or failed-without-signature row.
    journal.create(
        intent_id,
        side="sell" if input_mint != SOL_MINT else "buy",
        mint=output_mint if input_mint == SOL_MINT else input_mint,
        input_mint=input_mint,
        output_mint=output_mint,
        amount_raw=amount,
    )

    # Snapshot balances before submit so we can reconcile even if getTransaction is delayed.
    pre_sol, _ = (pre_sol_lamports, 0) if pre_sol_lamports is not None else rpc.get_sol_balance(owner)
    pre_in = 0
    pre_out = 0
    try:
        if input_mint != SOL_MINT:
            pre_in, _ = rpc.get_token_balance_raw(owner, input_mint)
        if output_mint != SOL_MINT:
            pre_out, _ = rpc.get_token_balance_raw(owner, output_mint)
    except Exception:
        pass
    pre_balances = {"sol_lamports": pre_sol, "in_raw": pre_in, "out_raw": pre_out}

    # Build: v2 first, v1 only if v2 *build* failed (nothing submitted yet).
    build_errors: list[str] = []
    built = None
    try:
        built = _build_v2(kp, input_mint, output_mint, amount, slippage_bps)
    except Exception as e:
        build_errors.append(f"v2 build: {e}")
        try:
            built = _build_v1(kp, input_mint, output_mint, amount, slippage_bps, priority_fee)
        except Exception as e2:
            build_errors.append(f"v1 build: {e2}")
            journal.update(intent_id, FAILED, error="build failed: " + " | ".join(build_errors))
            raise JupiterError("swap build failed: " + " | ".join(build_errors))
    journal.update(
        intent_id,
        CREATED,
        api=built["api"],
        request_id=built.get("request_id"),
        order_endpoint=built.get("order_endpoint"),
        endpoint=built.get("endpoint"),
        router=built.get("router"),
        quoted_in=built.get("quoted_in"),
        quoted_out=built.get("quoted_out"),
        notes="quoted amounts are estimates only",
    )

    try:
        assert_quote_fresh(built.get("last_valid_block_height"), get_height=get_block_height)
    except QuoteExpired:
        journal.update(intent_id, FAILED, error="quote expired before sign/submit")
        raise

    signed = sign_versioned_tx_b64(kp, built["tx_b64"])
    try:
        pre_sig = signature_from_signed_tx_b64(signed)
    except Exception as e:
        journal.update(
            intent_id,
            UNKNOWN,
            error=f"cannot extract signature before submit; refusing to broadcast: {e}",
            signed_tx_b64=signed,
            locked=True,
            broadcast_attempted=False,
        )
        raise tx_journal.TxUnknownError(None, intent_id, f"cannot persist signature before submit: {e}") from e

    journal.update(
        intent_id,
        SIGNED,
        signature=pre_sig,
        signed_tx_b64=signed,
        last_valid_block_height=built.get("last_valid_block_height"),
        request_id=built.get("request_id"),
        api=built["api"],
        locked=True,
    )

    max_outflow = int(cfg.get("max_tx_fee_lamports") or 1_000_000)
    # For a SOL-input swap, the wallet may spend `amount` plus fees and rent.
    if input_mint == SOL_MINT:
        max_outflow = amount + int(cfg.get("max_tx_fee_lamports") or 1_000_000) + int(cfg.get("rent_buffer_lamports") or 5_000_000)
    if not skip_simulate:
        try:
            tx_safety.validate_and_simulate(
                signed,
                wallet=owner,
                max_sol_outflow_lamports=max_outflow,
                pre_sol_lamports=int(pre_sol),
                simulate_fn=simulate_fn,
            )
        except tx_safety.TxSafetyError as e:
            journal.update(
                intent_id,
                FAILED,
                error=f"pre-submit safety: {e}",
                signature=pre_sig,
                signed_tx_b64=signed,
                broadcast_attempted=False,
                locked=False,
            )
            raise JupiterError(f"transaction failed safety/simulate checks: {e}") from e

    # Submit once. Any uncertainty after this point is UNKNOWN — no v1/v2 fallback.
    # The signature is already in the journal so a lost response can be reconciled.
    sig = pre_sig
    try:
        journal.update(intent_id, SIGNED, broadcast_attempted=True, signature=pre_sig, signed_tx_b64=signed, locked=True)
        if built["api"] == "v2_order_execute":
            reported = _submit_v2(signed, built["request_id"], built.get("last_valid_block_height"))
        else:
            reported = rpc.send_raw_transaction(signed)
        fields = dict(
            signature=pre_sig,
            signed_tx_b64=signed,
            api=built["api"],
            broadcast_attempted=True,
            locked=True,
        )
        if reported and str(reported) != str(pre_sig):
            fields["submit_reported_signature"] = str(reported)
        journal.update(intent_id, SUBMITTED, **fields)
    except Exception as e:
        # The request may have reached the network even if we saw an error.
        journal.update(
            intent_id,
            UNKNOWN,
            error=f"submit error (do not resubmit): {e}",
            signature=pre_sig,
            signed_tx_b64=signed,
            broadcast_attempted=True,
            locked=True,
        )
        raise tx_journal.TxUnknownError(pre_sig, intent_id, f"submit outcome unknown: {e}") from e

    timeout = int(confirm_timeout_s if confirm_timeout_s is not None else cfg.get("tx_confirm_timeout_seconds") or 60)
    kind, last = rpc.confirm_signature_outcome(sig, timeout_s=timeout)
    if kind == UNKNOWN:
        journal.update(intent_id, UNKNOWN, error="confirmation timeout; do not resubmit")
        raise tx_journal.TxUnknownError(sig, intent_id)
    if kind == FAILED:
        journal.update(intent_id, FAILED, error=str((last or {}).get("err")))
        raise JupiterError(f"tx failed on-chain sig={sig} err={(last or {}).get('err')}")
    journal.update(intent_id, CONFIRMED)

    settlement = _reconcile_fill(sig, owner, input_mint, output_mint, pre_balances=pre_balances)
    journal.update(
        intent_id,
        RECONCILED,
        in_amount_raw=settlement["in_amount_raw"],
        out_amount_raw=settlement["out_amount_raw"],
        fee_lamports=settlement["fee_lamports"],
        settlement=settlement,
    )
    row = journal.get_by_intent(intent_id)
    return _row_to_result(row, settlement=settlement)


def out_amount_ui(raw: int, decimals: int) -> float:
    """Convert raw to UI. Requires known decimals (0 is valid; unknown must raise)."""
    return float(raw_to_ui(raw, require_decimals(decimals)))
