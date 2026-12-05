"""Process-safe mint / intent locks. One in-flight live sell (or buy) per mint."""
from __future__ import annotations

import filelock_portable
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

import tx_journal
from tx_journal import CONFIRMED, SIGNED, SUBMITTED, UNKNOWN

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent

# Statuses that lock a position against a second live order of the same side.
IN_FLIGHT = {SIGNED, SUBMITTED, UNKNOWN, CONFIRMED}


class LockError(RuntimeError):
    pass


class DuplicateSellError(LockError):
    pass


class PositionLockedError(LockError):
    def __init__(self, mint: str, reason: str, intent_id: str | None = None):
        self.mint = mint
        self.reason = reason
        self.intent_id = intent_id
        super().__init__(f"position locked mint={mint} reason={reason} intent={intent_id}")


def _now() -> str:
    return datetime.now(TZ).isoformat()


class MintLock:
    """Exclusive filesystem lock for a mint. Prevents two processes selling the same position."""

    def __init__(self, mint: str, directory: Path | None = None):
        self.mint = mint
        self.directory = Path(directory) if directory is not None else ROOT / "locks"
        self.directory.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch if ch.isalnum() else "_" for ch in mint)[:80]
        self.path = self.directory / f"{safe}.lock"
        self._fp = None

    def acquire(self, blocking: bool = False) -> None:
        self._fp = open(self.path, "a+")
        try:
            filelock_portable.acquire(self._fp, blocking=blocking)
        except BlockingIOError as e:
            self._fp.close()
            self._fp = None
            raise LockError(f"mint {self.mint} already locked by another sell/buy") from e
        self._fp.seek(0)
        self._fp.truncate()
        self._fp.write(json.dumps({"mint": self.mint, "at": _now(), "pid": os.getpid()}))
        self._fp.flush()

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            filelock_portable.release(self._fp)
        finally:
            self._fp.close()
            self._fp = None

    def __enter__(self) -> "MintLock":
        self.acquire(blocking=False)
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@contextmanager
def try_lock_mint(mint: str, directory: Path | None = None) -> Iterator[MintLock]:
    lock = MintLock(mint, directory)
    lock.acquire(blocking=False)
    try:
        yield lock
    finally:
        lock.release()


def in_flight_orders(journal: tx_journal.Journal, mint: str, side: str | None = None) -> list[dict]:
    data = journal.load()
    out = []
    for row in data.get("orders") or []:
        if row.get("mint") != mint:
            continue
        if side and row.get("side") != side:
            continue
        status = row.get("status")
        if status in (SUBMITTED, UNKNOWN, CONFIRMED):
            out.append(dict(row))
        elif status == SIGNED and (row.get("broadcast_attempted") or row.get("signature")):
            # Signature already persisted: treat as possibly in-flight until reconciled.
            out.append(dict(row))
    return out


def assert_no_in_flight_sell(journal: tx_journal.Journal, mint: str, intent_id: str | None = None) -> None:
    """Refuse to start a new sell when another sell for this mint is in flight.

    The same intent may be resumed (confirm/reconcile only).
    """
    for row in in_flight_orders(journal, mint, side="sell"):
        if intent_id and row.get("intent_id") == intent_id:
            continue
        raise DuplicateSellError(
            f"sell already in flight for mint={mint} intent={row.get('intent_id')} "
            f"status={row.get('status')} sig={row.get('signature')}"
        )


def should_lock_position(row: dict | None) -> bool:
    if not row:
        return False
    status = row.get("status")
    if status in (SUBMITTED, UNKNOWN):
        return True
    if status == SIGNED and row.get("signature"):
        return True
    if status == CONFIRMED and not row.get("in_amount_raw"):
        return True
    return False


def lock_reason_for(row: dict) -> str:
    status = row.get("status")
    if status == UNKNOWN:
        return "UNKNOWN order; reconcile only, do not retry a new transaction"
    if status == SUBMITTED:
        return "SUBMITTED; awaiting confirmation"
    if status == SIGNED:
        return "SIGNED signature persisted; check chain, do not build a replacement"
    if status == CONFIRMED:
        return "CONFIRMED; awaiting fill reconcile"
    return f"locked by order status {status}"
