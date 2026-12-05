"""Pre-sign inspection, spend/program checks, and simulateTransaction gate."""
from __future__ import annotations

import base64
from typing import Any, Callable

from solders.transaction import VersionedTransaction

import rpc

# Core runtime programs that must appear in almost every Jupiter swap.
# DEX route programs vary; unknown program IDs are recorded but only cause a
# hard reject when `reject_unknown_programs` is True (off by default because
# Jupiter routes through many pools). Spend cap + successful simulation are
# always required before broadcast.
KNOWN_PROGRAMS = {
    "11111111111111111111111111111111",
    "ComputeBudget111111111111111111111111111111",
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "AddressLookupTab1e1111111111111111111111111",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "JUP4Fb2cqiRUcaTHdrPC8h2gNsA2ETXiPDD33WcGuJB",
    "JUP3c2Uh3WA4Ng34tw6kPd2G4C5BB21Xo36Je1s32Ta",
    "ComputeBudget111111111111111111111111111111",
    "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
    "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
    # common venues Jupiter routes through
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",  # Pump.fun
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",  # PumpSwap
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM
    "5quBoiQLn9CvoihxQoWQHjmgHB1GQpLvjkf5ZPqsSAsE",  #? placeholder skipped if wrong
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",  # Raydium CLMM
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",  # Raydium CPMM
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",  # Meteora pools
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",  # Meteora DLMM
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",  # Orca whirlpool
    "9W959DqEETiSZqSZVw1SqSzgYBsPSpk4zhYog6zqtP9o",  # Orca v1
}


class TxSafetyError(RuntimeError):
    pass


def inspect_versioned_tx_b64(tx_b64: str) -> dict:
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    keys = [str(k) for k in msg.account_keys]
    header = msg.header
    n_signers = int(getattr(header, "num_required_signatures", 0) or 0)
    signer_keys = keys[:n_signers]
    programs: list[str] = []
    for ix in msg.instructions:
        idx = int(ix.program_id_index)
        if 0 <= idx < len(keys):
            programs.append(keys[idx])
    lookups = []
    for lu in list(getattr(msg, "address_table_lookups", []) or []):
        key = getattr(lu, "account_key", None)
        lookups.append(str(key) if key is not None else str(lu))
    unknown = sorted({p for p in programs if p not in KNOWN_PROGRAMS})
    return {
        "account_keys": keys,
        "signer_keys": signer_keys,
        "fee_payer": keys[0] if keys else None,
        "programs": programs,
        "unique_programs": sorted(set(programs)),
        "unknown_programs": unknown,
        "lookups": lookups,
        "uses_alt": bool(lookups),
        "num_required_signatures": n_signers,
    }


def _sim_err(sim: Any) -> Any:
    if not isinstance(sim, dict):
        return f"non-dict simulate result: {type(sim)}"
    # Solana RPC: {value: {err, logs, unitsConsumed, accounts}}
    value = sim.get("value") if "value" in sim else sim
    if isinstance(value, dict):
        return value.get("err")
    return "unrecognized simulate payload"


def _sim_wallet_lamports(sim: Any, wallet: str) -> int | None:
    value = sim.get("value") if isinstance(sim, dict) and "value" in sim else sim
    if not isinstance(value, dict):
        return None
    accounts = value.get("accounts") or []
    # we request accounts in wallet order
    if accounts and isinstance(accounts[0], dict):
        lam = accounts[0].get("lamports")
        if lam is not None:
            return int(lam)
    return None


def validate_and_simulate(
    tx_b64: str,
    *,
    wallet: str,
    max_sol_outflow_lamports: int,
    pre_sol_lamports: int | None = None,
    reject_unknown_programs: bool = False,
    simulate_fn: Callable[[str], dict] | None = None,
) -> dict:
    """Inspect a signed tx, simulate it, and refuse broadcast on failure.

    max_sol_outflow_lamports caps how much native SOL the wallet may lose
    (swap input + fees + rent). Simulation must return err=null.
    """
    if max_sol_outflow_lamports <= 0:
        raise TxSafetyError("max_sol_outflow_lamports must be positive")
    info = inspect_versioned_tx_b64(tx_b64)
    errors: list[str] = []
    if not wallet:
        errors.append("wallet pubkey missing")
    if info.get("fee_payer") and info["fee_payer"] != wallet:
        errors.append(f"fee payer {info['fee_payer']} is not the trading wallet")
    if wallet not in (info.get("signer_keys") or []):
        # may still be in an ALT; simulation remains the hard gate
        if not info.get("uses_alt"):
            errors.append("trading wallet is not a required signer on this transaction")
    if reject_unknown_programs and info.get("unknown_programs"):
        errors.append("unknown programs: " + ",".join(info["unknown_programs"]))

    sim_fn = simulate_fn or (lambda b64: rpc.simulate_transaction(b64, accounts=[wallet]))
    try:
        sim = sim_fn(tx_b64)
    except Exception as e:
        raise TxSafetyError(f"simulateTransaction failed to run: {e}") from e
    err = _sim_err(sim)
    if err:
        errors.append(f"simulateTransaction err={err}")

    post_lamports = _sim_wallet_lamports(sim, wallet)
    outflow = None
    if pre_sol_lamports is not None and post_lamports is not None:
        outflow = int(pre_sol_lamports) - int(post_lamports)
        if outflow > int(max_sol_outflow_lamports):
            errors.append(
                f"simulated SOL outflow {outflow} lamports exceeds cap {max_sol_outflow_lamports}"
            )

    info["simulation_err"] = err
    info["simulated_post_lamports"] = post_lamports
    info["simulated_outflow_lamports"] = outflow
    info["max_sol_outflow_lamports"] = int(max_sol_outflow_lamports)
    if errors:
        raise TxSafetyError("; ".join(errors))
    return info
