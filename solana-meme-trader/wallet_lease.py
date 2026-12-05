#!/usr/bin/env python3
"""Single live-manager lease so two machines cannot trade the same wallet.

A local flock only works on one host. Each machine has an instance_id (never
packed in the migrate zip). The lease file records who may buy/sell. A
snapshot copied from another machine is a foreign held lease: this process
must refuse EXIT_ONLY/LIVE start and refuse live buys/sells until the old
daemon is stopped and a WALLET_TAKEOVER file is present (or the old host
wrote status=released).

Unknown on-chain signatures that are not in the local journal / known list
are treated as another manager still trading, and also block live buys/sells.

This module never logs or reads secret key material. It may read the public
key via wallet_io.public_key_str.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent

LEASE_NAME = "wallet_lease.json"
INSTANCE_NAME = "instance_id"
TAKEOVER_NAME = "WALLET_TAKEOVER"
KNOWN_SIGS_NAME = "known_signatures.json"
LEASE_CONFLICT_EXIT = 2
TAKEOVER_PHRASE = "OLD_MACHINE_STOPPED"


class LeaseError(RuntimeError):
    pass


class ForeignLeaseError(LeaseError):
    pass


def now_iso() -> str:
    return datetime.now(TZ).isoformat()


def _ops(root: Path) -> Path:
    p = root / "ops"
    p.mkdir(parents=True, exist_ok=True)
    return p


def instance_path(root: Path | None = None) -> Path:
    return _ops(root or ROOT) / INSTANCE_NAME


def lease_path(root: Path | None = None) -> Path:
    return _ops(root or ROOT) / LEASE_NAME


def takeover_path(root: Path | None = None) -> Path:
    return (root or ROOT) / TAKEOVER_NAME


def known_sigs_paths(root: Path | None = None) -> list[Path]:
    root = root or ROOT
    return [
        root / "ops" / KNOWN_SIGS_NAME,
        root / "migrate_data" / KNOWN_SIGS_NAME,
    ]


def get_instance_id(root: Path | None = None, *, create: bool = True) -> str:
    path = instance_path(root)
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    if not create:
        raise LeaseError("instance_id missing")
    value = str(uuid.uuid4())
    path.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


def load_lease(root: Path | None = None) -> dict | None:
    path = lease_path(root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise LeaseError(f"lease file unreadable: {e}") from e
    if not isinstance(data, dict):
        raise LeaseError("lease file is not an object")
    return data


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def write_lease(payload: dict, root: Path | None = None) -> dict:
    payload = dict(payload)
    payload["updated_at"] = now_iso()
    payload["updated_wall"] = time.time()
    _atomic_write(lease_path(root), payload)
    return payload


def load_takeover(root: Path | None = None) -> dict | None:
    path = takeover_path(root)
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    if text[0] == "{":
        data = json.loads(text)
    else:
        data = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def takeover_is_valid(lease: dict | None, wallet: str, root: Path | None = None) -> tuple[bool, str]:
    data = load_takeover(root)
    if not data:
        return False, "no WALLET_TAKEOVER file"
    tw = str(data.get("wallet") or "").strip()
    if tw != wallet:
        return False, "WALLET_TAKEOVER wallet mismatch"
    confirm = str(data.get("confirm") or "").strip()
    if confirm != TAKEOVER_PHRASE:
        return False, f"WALLET_TAKEOVER confirm must be {TAKEOVER_PHRASE}"
    old_id = str(data.get("old_instance_id") or "").strip()
    if not old_id:
        return False, "WALLET_TAKEOVER missing old_instance_id"
    if lease and lease.get("instance_id") and lease.get("instance_id") != old_id:
        return False, "WALLET_TAKEOVER old_instance_id does not match current lease"
    return True, "ok"


def is_foreign(lease: dict | None, instance_id: str) -> bool:
    if not lease:
        return False
    owner = str(lease.get("instance_id") or "")
    return bool(owner) and owner != instance_id


def _hostname() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return "unknown"


def _new_lease(wallet: str, instance_id: str, mode: str, *, previous: dict | None = None) -> dict:
    row = {
        "wallet": wallet,
        "instance_id": instance_id,
        "hostname": _hostname(),
        "pid": os.getpid(),
        "mode": mode,
        "status": "held",
        "packaged": False,
        "acquired_at": now_iso(),
        "acquired_wall": time.time(),
        "heartbeat_at": now_iso(),
        "heartbeat_wall": time.time(),
    }
    if previous:
        row["previous_instance_id"] = previous.get("instance_id")
        row["previous_status"] = previous.get("status")
        row["previous_hostname"] = previous.get("hostname")
    return row


def acquire_lease(
    wallet: str,
    mode: str,
    root: Path | None = None,
    *,
    allow_create: bool = True,
) -> tuple[dict, str]:
    """Acquire or renew the live-management lease. Raises ForeignLeaseError if blocked."""
    if not wallet:
        raise LeaseError("wallet pubkey required")
    instance_id = get_instance_id(root, create=True)
    lease = load_lease(root)
    if lease and lease.get("wallet") and lease.get("wallet") != wallet:
        raise LeaseError("lease wallet does not match this wallet.json pubkey")

    if lease and not is_foreign(lease, instance_id):
        lease["status"] = "held"
        lease["mode"] = mode
        lease["pid"] = os.getpid()
        lease["hostname"] = _hostname()
        lease["packaged"] = False
        lease["heartbeat_at"] = now_iso()
        lease["heartbeat_wall"] = time.time()
        return write_lease(lease, root), "renewed"

    if is_foreign(lease, instance_id):
        released = (lease or {}).get("status") == "released"
        ok, why = takeover_is_valid(lease, wallet, root)
        if not (released or ok):
            raise ForeignLeaseError(
                "another instance holds this wallet lease "
                f"(instance_id={lease.get('instance_id')} host={lease.get('hostname')} "
                f"status={lease.get('status')} packaged={lease.get('packaged')}). "
                "Stop the old machine EXIT_ONLY/LIVE daemon first, then either run "
                "`python wallet_lease.py release` on the old host or place WALLET_TAKEOVER "
                f"with confirm={TAKEOVER_PHRASE}."
            )
        if not released and not ok:
            raise ForeignLeaseError(why)
        if not ok and released:
            # released on disk is enough (operator copied a released lease)
            pass
        elif not ok:
            raise ForeignLeaseError(why)

    if lease is None and not allow_create:
        raise LeaseError("no lease to acquire")

    row = _new_lease(wallet, instance_id, mode, previous=lease)
    return write_lease(row, root), "acquired"


def refresh_lease(wallet: str, root: Path | None = None) -> tuple[bool, str]:
    instance_id = get_instance_id(root, create=False) if instance_path(root or ROOT).exists() else None
    if not instance_id:
        return False, "no instance_id"
    lease = load_lease(root)
    if not lease:
        return False, "no lease"
    if is_foreign(lease, instance_id):
        return False, "foreign lease"
    if lease.get("wallet") and lease.get("wallet") != wallet:
        return False, "wallet mismatch"
    if lease.get("status") != "held":
        return False, f"lease status {lease.get('status')}"
    lease["pid"] = os.getpid()
    lease["heartbeat_at"] = now_iso()
    lease["heartbeat_wall"] = time.time()
    write_lease(lease, root)
    return True, "ok"


def release_lease(root: Path | None = None, *, force: bool = False) -> dict:
    instance_id = get_instance_id(root, create=False) if instance_path(root or ROOT).exists() else None
    lease = load_lease(root)
    if not lease:
        raise LeaseError("no lease to release")
    if not force and instance_id and is_foreign(lease, instance_id):
        raise ForeignLeaseError("refusing to release a lease owned by another instance")
    lease["status"] = "released"
    lease["released_at"] = now_iso()
    lease["released_wall"] = time.time()
    lease["packaged"] = False
    return write_lease(lease, root)


def journal_signatures(root: Path | None = None) -> set[str]:
    root = root or ROOT
    out: set[str] = set()
    journal = root / "tx_journal.json"
    if journal.exists():
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
            for row in data.get("orders") or []:
                sig = row.get("signature") or row.get("submit_reported_signature")
                if sig:
                    out.add(str(sig))
        except Exception:
            pass
    trades = root / "trades.jsonl"
    if trades.exists():
        try:
            for line in trades.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                sig = row.get("signature") or row.get("sig") or row.get("tx")
                if sig:
                    out.add(str(sig))
        except Exception:
            pass
    for path in known_sigs_paths(root):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            sigs = data if isinstance(data, list) else data.get("signatures") or data.get("sigs") or []
            for sig in sigs:
                if sig:
                    out.add(str(sig))
        except Exception:
            pass
    return out


def fetch_recent_signatures(owner: str, limit: int = 30) -> list[str]:
    import rpc

    rows = rpc.rpc("getSignaturesForAddress", [owner, {"limit": int(limit)}]) or []
    out = []
    for row in rows:
        if isinstance(row, dict) and row.get("signature"):
            out.append(str(row["signature"]))
        elif isinstance(row, str):
            out.append(row)
    return out


def foreign_chain_activity(
    wallet: str,
    root: Path | None = None,
    *,
    rpc_enabled: bool = True,
) -> tuple[list[str], str]:
    """Return unknown signatures and a reason. Empty list means none found or RPC skipped."""
    if not rpc_enabled:
        return [], "rpc_skipped"
    known = journal_signatures(root)
    try:
        recent = fetch_recent_signatures(wallet)
    except Exception as e:
        return [], f"rpc_error:{type(e).__name__}:{e}"
    unknown = [s for s in recent if s not in known]
    if unknown:
        return unknown, "unknown_signatures"
    return [], "ok"


def assert_may_trade(
    action: str,
    wallet: str | None = None,
    root: Path | None = None,
    *,
    check_chain: bool = True,
    rpc_enabled: bool = True,
) -> tuple[bool, str]:
    """Gate live buy/sell. Never returns True if another instance is the manager."""
    root = root or ROOT
    try:
        if wallet is None:
            from wallet_io import public_key_str

            wallet = public_key_str()
        instance_id = get_instance_id(root, create=False) if instance_path(root).exists() else None
        lease = load_lease(root)
        if not lease:
            return False, "no wallet lease; live buy/sell refused until this machine acquires the lease"
        if not instance_id:
            return False, "no instance_id; live buy/sell refused"
        if lease.get("wallet") and lease.get("wallet") != wallet:
            return False, "lease wallet does not match this wallet.json pubkey"
        if is_foreign(lease, instance_id) or lease.get("status") != "held":
            return (
                False,
                "foreign or inactive wallet lease "
                f"(instance={lease.get('instance_id')} status={lease.get('status')} "
                f"host={lease.get('hostname')}); refuse {action}",
            )
        if check_chain:
            unknown, why = foreign_chain_activity(wallet, root, rpc_enabled=rpc_enabled)
            if why.startswith("rpc_error"):
                # Steady-state: do not disable hard stops on a transient RPC error.
                return True, f"lease_ok_rpc_unverified:{why}"
            if unknown:
                preview = ",".join(u[:16] + "…" for u in unknown[:3])
                return False, f"unknown wallet signatures (possible other manager): {preview}"
        return True, "ok"
    except Exception as e:
        return False, f"lease check failed: {type(e).__name__}: {e}"


def status_report(root: Path | None = None, wallet: str | None = None) -> dict:
    root = root or ROOT
    instance = None
    if instance_path(root).exists():
        instance = get_instance_id(root, create=False)
    lease = load_lease(root)
    takeover = load_takeover(root)
    foreign = is_foreign(lease, instance or "") if lease else False
    return {
        "instance_id": instance,
        "lease": lease,
        "foreign": foreign,
        "takeover_present": bool(takeover),
        "wallet": wallet,
    }


def snapshot_for_pack(root: Path | None = None, wallet: str | None = None) -> dict:
    """Lease snapshot shipped in the zip so a new host refuses live start by default."""
    root = root or ROOT
    instance_id = get_instance_id(root, create=True)
    lease = load_lease(root) or {}
    if wallet is None:
        wallet = lease.get("wallet")
        if not wallet:
            try:
                from wallet_io import public_key_str

                wallet = public_key_str()
            except Exception:
                wallet = None
    snap = {
        "wallet": wallet,
        "instance_id": lease.get("instance_id") or instance_id,
        "hostname": lease.get("hostname") or _hostname(),
        "pid": lease.get("pid"),
        "mode": lease.get("mode") or "EXIT_ONLY",
        "status": "held",
        "packaged": True,
        "source": "migrate_pack",
        "acquired_at": lease.get("acquired_at") or now_iso(),
        "heartbeat_at": lease.get("heartbeat_at") or now_iso(),
        "packed_at": now_iso(),
        "note": "Foreign held lease from the source machine. Do not start EXIT_ONLY/LIVE on the new host until the old daemon is stopped and WALLET_TAKEOVER is placed.",
    }
    return snap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "status"
    root = ROOT
    if cmd == "status":
        print(json.dumps(status_report(root), ensure_ascii=False, indent=2, default=str))
        return 0
    if cmd == "release":
        force = "--force" in argv
        row = release_lease(root, force=force)
        print(json.dumps(row, ensure_ascii=False, indent=2, default=str))
        return 0
    if cmd == "snapshot":
        print(json.dumps(snapshot_for_pack(root), ensure_ascii=False, indent=2, default=str))
        return 0
    print("usage: wallet_lease.py [status|release|snapshot]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
