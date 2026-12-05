"""Parse Token-2022 mint extensions. Fail-closed if safety cannot be confirmed."""
from __future__ import annotations

import struct
from typing import Any

# Official SPL Token-2022 ExtensionType discriminant order.
EXTENSION_NAMES = {
    0: "Uninitialized",
    1: "TransferFeeConfig",
    2: "TransferFeeAmount",
    3: "MintCloseAuthority",
    4: "ConfidentialTransferMint",
    5: "ConfidentialTransferAccount",
    6: "DefaultAccountState",
    7: "ImmutableOwner",
    8: "MemoTransfer",
    9: "NonTransferable",
    10: "InterestBearingConfig",
    11: "CpiGuard",
    12: "PermanentDelegate",
    13: "NonTransferableAccount",
    14: "TransferHook",
    15: "TransferHookAccount",
    16: "ConfidentialTransferFeeConfig",
    17: "ConfidentialTransferFeeAmount",
    18: "MetadataPointer",
    19: "TokenMetadata",
    20: "GroupPointer",
    21: "TokenGroup",
    22: "GroupMemberPointer",
    23: "TokenGroupMember",
    24: "ConfidentialMintBurn",
    25: "ScaledUiAmount",
    26: "Pausable",
    27: "PausableAccount",
}

# Extensions that can block or silently tax exits / seize funds.
DANGEROUS = {
    "TransferFeeConfig",
    "TransferHook",
    "PermanentDelegate",
    "NonTransferable",
    "MintCloseAuthority",
    "ConfidentialTransferMint",
    "ConfidentialTransferFeeConfig",
    "ConfidentialMintBurn",
    "Pausable",
    "DefaultAccountState",  # dangerous if frozen
}

# Harmless or informational (do not by themselves block).
BENIGN = {
    "Uninitialized",
    "ImmutableOwner",
    "MemoTransfer",
    "MetadataPointer",
    "TokenMetadata",
    "GroupPointer",
    "TokenGroup",
    "GroupMemberPointer",
    "TokenGroupMember",
    "CpiGuard",
    "ScaledUiAmount",
    "InterestBearingConfig",
}

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
MINT_LAYOUT_SIZE = 82
ACCOUNT_TYPE_MINT = 1


class Token2022Error(RuntimeError):
    pass


def _u16(data: bytes, i: int) -> int:
    return struct.unpack_from("<H", data, i)[0]


def _u64(data: bytes, i: int) -> int:
    return struct.unpack_from("<Q", data, i)[0]


def parse_transfer_fee_config(blob: bytes) -> dict:
    # authorities 32+32, withheld u64, older TransferFee, newer TransferFee
    # TransferFee: epoch u64, maximum_fee u64, transfer_fee_basis_points u16
    out: dict[str, Any] = {"raw_len": len(blob)}
    if len(blob) < 32 + 32 + 8 + (8 + 8 + 2) * 2:
        out["parse_error"] = "TransferFeeConfig too short"
        return out
    off = 64 + 8
    older_bps = struct.unpack_from("<H", blob, off + 16)[0]
    newer_off = off + 18
    newer_bps = struct.unpack_from("<H", blob, newer_off + 16)[0]
    out["older_transfer_fee_bps"] = older_bps
    out["newer_transfer_fee_bps"] = newer_bps
    out["max_fee_bps"] = max(older_bps, newer_bps)
    return out


def parse_default_account_state(blob: bytes) -> dict:
    # 0 uninit, 1 initialized, 2 frozen
    state = blob[0] if blob else None
    names = {0: "uninitialized", 1: "initialized", 2: "frozen"}
    return {"state": state, "state_name": names.get(state, "unknown")}


def parse_tlv(data: bytes) -> list[dict]:
    """Parse Token-2022 mint TLVs after the 82-byte base mint (+ account type)."""
    if len(data) <= MINT_LAYOUT_SIZE:
        return []
    i = MINT_LAYOUT_SIZE
    # Optional padding to 165 is used by some accounts; account type is the first
    # non-zero or explicit type byte after 82. Official layout: byte 82 is account_type.
    acct_type = data[i]
    i += 1
    if acct_type not in (0, ACCOUNT_TYPE_MINT):
        # Some mints insert padding zeros then type; skip zeros.
        while i < len(data) and data[i - 1] == 0:
            if data[i] == ACCOUNT_TYPE_MINT:
                i += 1
                acct_type = ACCOUNT_TYPE_MINT
                break
            i += 1
        else:
            # Still try to parse TLVs from here if enough bytes remain.
            pass
    exts = []
    while i + 4 <= len(data):
        typ = _u16(data, i)
        length = _u16(data, i + 2)
        i += 4
        if typ == 0 and length == 0:
            # padding / end
            if all(b == 0 for b in data[i - 4 :]):
                break
        if i + length > len(data):
            exts.append({"type": typ, "name": EXTENSION_NAMES.get(typ, f"Unknown_{typ}"), "error": "truncated", "length": length})
            break
        blob = data[i : i + length]
        i += length
        name = EXTENSION_NAMES.get(typ, f"Unknown_{typ}")
        rec: dict[str, Any] = {"type": typ, "name": name, "length": length}
        if name == "TransferFeeConfig":
            rec.update(parse_transfer_fee_config(blob))
        elif name == "DefaultAccountState":
            rec.update(parse_default_account_state(blob))
        exts.append(rec)
    return exts


def inspect_mint(owner_program: str, raw: bytes | None, decimals: int | None = None) -> dict:
    """Return a structured safety report. Never defaults to 'safe' on parse failure."""
    report: dict[str, Any] = {
        "program": owner_program,
        "is_token2022": owner_program == TOKEN_2022_PROGRAM,
        "is_token": owner_program == TOKEN_PROGRAM,
        "decimals": decimals,
        "extensions": [],
        "ok": False,
        "reasons": [],
    }
    if owner_program == TOKEN_PROGRAM:
        report["ok"] = True
        report["reasons"].append("legacy Token program (no Token-2022 extensions)")
        return report
    if owner_program != TOKEN_2022_PROGRAM:
        report["reasons"].append(f"account is not a Token/Token-2022 mint: owner={owner_program}")
        return report
    if not raw:
        report["reasons"].append("mint raw bytes missing; cannot confirm extensions")
        return report
    if len(raw) < MINT_LAYOUT_SIZE:
        report["reasons"].append(f"mint account too short ({len(raw)} bytes)")
        return report
    try:
        exts = parse_tlv(raw)
    except Exception as e:
        report["reasons"].append(f"TLV parse failed: {type(e).__name__}: {e}")
        return report
    report["extensions"] = exts
    names = [e.get("name") for e in exts]
    for e in exts:
        name = e.get("name") or ""
        if name.startswith("Unknown_"):
            report["reasons"].append(f"unknown extension {name}; fail-closed")
        elif name == "TransferFeeConfig":
            bps = int(e.get("max_fee_bps") or 0)
            if e.get("parse_error"):
                report["reasons"].append(f"TransferFeeConfig unreadable: {e['parse_error']}")
            elif bps > 0:
                report["reasons"].append(f"TransferFeeConfig fee {bps} bps would tax exits")
            # 0 bps is still an authority that could be changed later — reject if authorities exist.
            # Conservative: any TransferFeeConfig present is a veto.
            if bps == 0 and not e.get("parse_error"):
                report["reasons"].append("TransferFeeConfig present (authorities can change fee later)")
        elif name == "DefaultAccountState":
            if e.get("state") == 2 or e.get("state_name") == "frozen":
                report["reasons"].append("DefaultAccountState=frozen")
            elif e.get("state_name") == "unknown" or e.get("state") is None:
                report["reasons"].append("DefaultAccountState unreadable")
        elif name in DANGEROUS:
            report["reasons"].append(f"dangerous extension: {name}")
        elif name not in BENIGN:
            report["reasons"].append(f"unclassified extension: {name}; fail-closed")
    if report["reasons"]:
        report["ok"] = False
    else:
        report["ok"] = True
        report["reasons"].append("Token-2022 extensions reviewed; no blocking extension")
    return report


def allow_open(report: dict) -> tuple[bool, str]:
    if not report or not report.get("ok"):
        return False, "; ".join(report.get("reasons") or ["Token-2022 safety unconfirmed"])
    return True, report["reasons"][-1] if report.get("reasons") else "ok"
