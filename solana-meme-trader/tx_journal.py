"""Persistent swap/order journal and state machine.

States: CREATED, SIGNED, SUBMITTED, CONFIRMED, FAILED, UNKNOWN, RECONCILED.

Once an intent reaches SUBMITTED (or UNKNOWN after a submit attempt), a new
transaction must never be sent for the same intent. UNKNOWN may only move
into on-chain reconciliation (CONFIRMED / FAILED / RECONCILED).
"""
from __future__ import annotations

import filelock_portable
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")

CREATED = "CREATED"
SIGNED = "SIGNED"
SUBMITTED = "SUBMITTED"
CONFIRMED = "CONFIRMED"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"
RECONCILED = "RECONCILED"

ALL_STATES = (CREATED, SIGNED, SUBMITTED, CONFIRMED, FAILED, UNKNOWN, RECONCILED)

# After a submit attempt we must never build/send a replacement transaction.
NO_RESUBMIT_STATES = {SUBMITTED, CONFIRMED, FAILED, UNKNOWN, RECONCILED}
# If these are present with a signature, caller must resume confirm/reconcile.
RESUME_STATES = {SIGNED, SUBMITTED, UNKNOWN, CONFIRMED, RECONCILED}

ALLOWED_TRANSITIONS = {
    CREATED: {SIGNED, FAILED, CREATED, UNKNOWN},
    SIGNED: {SUBMITTED, FAILED, UNKNOWN},
    SUBMITTED: {CONFIRMED, FAILED, UNKNOWN},
    UNKNOWN: {CONFIRMED, FAILED, RECONCILED, UNKNOWN},
    CONFIRMED: {RECONCILED, FAILED},
    FAILED: {RECONCILED},
    RECONCILED: set(),
}


class JournalError(RuntimeError):
    pass


class DuplicateIntentError(JournalError):
    """This intent was already submitted; do not send another transaction."""

    def __init__(self, intent_id: str, record: dict):
        self.intent_id = intent_id
        self.record = record
        super().__init__(
            f"intent already submitted or finalized: {intent_id} status={record.get('status')} sig={record.get('signature')}"
        )


class TxUnknownError(JournalError):
    """Submitted (or possibly submitted) but confirmation timed out / was lost."""

    def __init__(self, signature: str | None, intent_id: str | None = None, message: str = ""):
        self.signature = signature
        self.intent_id = intent_id
        super().__init__(message or f"tx status UNKNOWN sig={signature} intent={intent_id}")


def _now() -> str:
    return datetime.now(TZ).isoformat()


def _default() -> dict:
    return {"orders": []}


class Journal:
    def __init__(self, path: Path, on_change=None):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.on_change = on_change

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = open(self.lock_path, "a+")
        try:
            filelock_portable.acquire(fd, blocking=True)
            yield
        finally:
            try:
                filelock_portable.release(fd)
            finally:
                fd.close()

    def load(self) -> dict:
        if not self.path.exists():
            return _default()
        try:
            data = json.loads(self.path.read_text())
        except Exception as e:
            raise JournalError(f"journal file corrupt: {self.path}: {e}") from e
        if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
            raise JournalError(f"journal file missing orders list: {self.path}")
        return data

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, self.path)
        if self.on_change:
            try:
                self.on_change(data)
            except Exception:
                pass

    def get_by_intent(self, intent_id: str) -> dict | None:
        data = self.load()
        for row in data["orders"]:
            if row.get("intent_id") == intent_id:
                return dict(row)
        return None

    def get_by_signature(self, signature: str) -> dict | None:
        if not signature:
            return None
        data = self.load()
        for row in data["orders"]:
            if row.get("signature") == signature:
                return dict(row)
        return None

    def unconfirmed(self) -> list[dict]:
        data = self.load()
        return [dict(r) for r in data["orders"] if r.get("status") in (SUBMITTED, UNKNOWN)]

    def create(self, intent_id: str, **fields: Any) -> dict:
        if not intent_id:
            raise JournalError("intent_id required")
        with self._locked():
            data = self.load()
            existing = next((r for r in data["orders"] if r.get("intent_id") == intent_id), None)
            if existing:
                if existing.get("status") in NO_RESUBMIT_STATES and (
                    existing.get("signature") or existing.get("status") in (SUBMITTED, UNKNOWN, CONFIRMED, RECONCILED)
                ):
                    raise DuplicateIntentError(intent_id, existing)
                if existing.get("status") in (CREATED, SIGNED) or (
                    existing.get("status") == FAILED and not existing.get("signature")
                ):
                    # reusable pre-submit record
                    existing.update({k: v for k, v in fields.items() if v is not None})
                    existing["status"] = CREATED
                    existing["updated_at"] = _now()
                    self._save(data)
                    return dict(existing)
                raise DuplicateIntentError(intent_id, existing)
            row = {
                "intent_id": intent_id,
                "status": CREATED,
                "signature": None,
                "signed_tx_b64": None,
                "submit_reported_signature": None,
                "broadcast_attempted": False,
                "created_at": _now(),
                "updated_at": _now(),
                "side": fields.get("side"),
                "mint": fields.get("mint"),
                "input_mint": fields.get("input_mint"),
                "output_mint": fields.get("output_mint"),
                "amount_raw": fields.get("amount_raw"),
                "in_amount_raw": None,
                "out_amount_raw": None,
                "fee_lamports": None,
                "api": fields.get("api"),
                "error": None,
                "notes": fields.get("notes") or "",
                "locked": False,
            }
            for k, v in fields.items():
                if k not in row and v is not None:
                    row[k] = v
            data["orders"].append(row)
            self._save(data)
            return dict(row)

    def update(self, intent_id: str, status: str, **fields: Any) -> dict:
        if status not in ALL_STATES:
            raise JournalError(f"invalid status {status}")
        with self._locked():
            data = self.load()
            row = next((r for r in data["orders"] if r.get("intent_id") == intent_id), None)
            if row is None:
                raise JournalError(f"intent not found: {intent_id}")
            current = row.get("status")
            if status != current and status not in ALLOWED_TRANSITIONS.get(current, set()):
                raise JournalError(f"illegal transition {current} -> {status} for {intent_id}")
            row["status"] = status
            row["updated_at"] = _now()
            for k, v in fields.items():
                if v is not None:
                    row[k] = v
            self._save(data)
            return dict(row)

    def can_submit(self, intent_id: str) -> tuple[bool, dict | None, str]:
        row = self.get_by_intent(intent_id)
        if row is None:
            return True, None, "new"
        st = row.get("status")
        if row.get("broadcast_attempted") or st in (SUBMITTED, UNKNOWN, CONFIRMED, RECONCILED):
            return False, row, f"no_resubmit:{st}"
        if st in (CREATED, SIGNED):
            if st == SIGNED and row.get("signature"):
                # Same signed bytes may be submitted once; a replacement tx is forbidden.
                return True, row, "signed_ready"
            return True, row, "pre_submit"
        if st == FAILED and not row.get("broadcast_attempted"):
            return True, row, "failed_before_submit"
        return False, row, f"no_resubmit:{st}"

    def mark_locked(self, intent_id: str, reason: str) -> dict:
        return self.update(intent_id, self.get_by_intent(intent_id)["status"], locked=True, lock_reason=reason)
