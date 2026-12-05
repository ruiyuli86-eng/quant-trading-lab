"""SQLite WAL store. Dual-writes order/position/risk state; never deletes original JSON history."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import modes

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
SCHEMA_PATH = ROOT / "schema.sql"
DEFAULT_DB = ROOT / "trader.db"

_local = threading.local()


class DBError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(TZ).isoformat()


def db_path_from_config(cfg: dict | None = None) -> Path:
    cfg = cfg or {}
    name = cfg.get("db_path") or "trader.db"
    p = Path(name)
    return p if p.is_absolute() else ROOT / p


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DEFAULT_DB
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _apply_schema(conn: sqlite3.Connection) -> None:
    sql = SCHEMA_PATH.read_text()
    conn.executescript(sql)


def init_db(path: Path | None = None, cfg: dict | None = None) -> sqlite3.Connection:
    conn = connect(path or db_path_from_config(cfg))
    _apply_schema(conn)
    # seed default mode if empty
    row = conn.execute("SELECT mode FROM run_mode WHERE id = 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO run_mode (id, mode, updated_at, reason) VALUES (1, ?, ?, ?)",
            (modes.DEFAULT_MODE, _now(), "initialized to OBSERVE"),
        )
        conn.execute(
            "INSERT INTO mode_audit (from_mode, to_mode, reason, at) VALUES (?, ?, ?, ?)",
            (None, modes.DEFAULT_MODE, "initialized to OBSERVE", _now()),
        )
    seed_strategies(conn)
    return conn


def seed_strategies(conn: sqlite3.Connection) -> None:
    defaults = [
        ("baseline", 1, "benchmark", "original TP/SL ladder; live-book reference only"),
        ("A", 0, "paper", "stub: independent paper strategy A"),
        ("B", 0, "paper", "stub: independent paper strategy B"),
        ("C", 0, "paper", "stub: independent paper strategy C"),
        ("D", 0, "paper_only", "experimental strategy D, paper/simulate only"),
    ]
    for name, enabled, scope, note in defaults:
        conn.execute(
            """
            INSERT OR IGNORE INTO strategy_state (name, enabled, run_scope, last_signal, updated_at, payload_json)
            VALUES (?, ?, ?, NULL, ?, ?)
            """,
            (name, enabled, scope, _now(), json.dumps({"note": note}, ensure_ascii=False)),
        )


@contextmanager
def session(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = init_db(path)
    try:
        yield conn
    finally:
        conn.close()


def journal_mode(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA journal_mode").fetchone()
    return str(row[0]).lower() if row else ""


def get_mode(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT mode FROM run_mode WHERE id = 1").fetchone()
    return (row["mode"] if row else modes.DEFAULT_MODE) or modes.DEFAULT_MODE


def set_mode(conn: sqlite3.Connection, new_mode: str, reason: str = "") -> str:
    """Record a mode change with audit. Unauthorized LIVE/EXIT_ONLY is forced to OBSERVE."""
    new_mode = modes.normalize_mode(new_mode)
    ok, why = modes.mode_is_authorized(new_mode)
    applied = new_mode if ok else modes.DEFAULT_MODE
    detail = reason or ""
    if not ok:
        detail = (detail + " | " if detail else "") + why + "; forced OBSERVE"
    prev = get_mode(conn)
    conn.execute(
        "UPDATE run_mode SET mode = ?, updated_at = ?, reason = ? WHERE id = 1",
        (applied, _now(), detail),
    )
    if conn.execute("SELECT changes()").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO run_mode (id, mode, updated_at, reason) VALUES (1, ?, ?, ?)",
            (applied, _now(), detail),
        )
    if prev != applied or new_mode != applied or new_mode != prev:
        conn.execute(
            "INSERT INTO mode_audit (from_mode, to_mode, reason, at) VALUES (?, ?, ?, ?)",
            (prev, applied, detail if new_mode == applied else f"requested {new_mode}; {detail}", _now()),
        )
    return applied


def record_risk_event(conn: sqlite3.Connection, kind: str, detail: str, payload: dict | None = None) -> None:
    conn.execute(
        "INSERT INTO risk_events (kind, detail, at, payload_json) VALUES (?, ?, ?, ?)",
        (kind, detail, _now(), json.dumps(payload or {}, ensure_ascii=False)),
    )


def upsert_order(conn: sqlite3.Connection, row: dict) -> None:
    payload = {k: v for k, v in row.items() if k != "signed_tx_b64"}
    # signed tx is stored in its column; keep it out of the general payload copy if huge
    conn.execute(
        """
        INSERT INTO orders (
            intent_id, status, signature, signed_tx_b64, submit_reported_signature,
            broadcast_attempted, side, mint, input_mint, output_mint, amount_raw,
            in_amount_raw, out_amount_raw, fee_lamports, ata_rent_lamports,
            last_valid_block_height, api, error, notes, locked, created_at, updated_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(intent_id) DO UPDATE SET
            status=excluded.status,
            signature=COALESCE(excluded.signature, orders.signature),
            signed_tx_b64=COALESCE(excluded.signed_tx_b64, orders.signed_tx_b64),
            submit_reported_signature=COALESCE(excluded.submit_reported_signature, orders.submit_reported_signature),
            broadcast_attempted=MAX(orders.broadcast_attempted, excluded.broadcast_attempted),
            side=COALESCE(excluded.side, orders.side),
            mint=COALESCE(excluded.mint, orders.mint),
            input_mint=COALESCE(excluded.input_mint, orders.input_mint),
            output_mint=COALESCE(excluded.output_mint, orders.output_mint),
            amount_raw=COALESCE(excluded.amount_raw, orders.amount_raw),
            in_amount_raw=COALESCE(excluded.in_amount_raw, orders.in_amount_raw),
            out_amount_raw=COALESCE(excluded.out_amount_raw, orders.out_amount_raw),
            fee_lamports=COALESCE(excluded.fee_lamports, orders.fee_lamports),
            ata_rent_lamports=COALESCE(excluded.ata_rent_lamports, orders.ata_rent_lamports),
            last_valid_block_height=COALESCE(excluded.last_valid_block_height, orders.last_valid_block_height),
            api=COALESCE(excluded.api, orders.api),
            error=COALESCE(excluded.error, orders.error),
            notes=COALESCE(excluded.notes, orders.notes),
            locked=excluded.locked,
            updated_at=excluded.updated_at,
            payload_json=excluded.payload_json
        """,
        (
            row.get("intent_id"),
            row.get("status"),
            row.get("signature"),
            row.get("signed_tx_b64"),
            row.get("submit_reported_signature"),
            1 if row.get("broadcast_attempted") else 0,
            row.get("side"),
            row.get("mint"),
            row.get("input_mint"),
            row.get("output_mint"),
            row.get("amount_raw"),
            row.get("in_amount_raw"),
            row.get("out_amount_raw"),
            row.get("fee_lamports"),
            row.get("ata_rent_lamports"),
            row.get("last_valid_block_height"),
            row.get("api"),
            row.get("error"),
            row.get("notes"),
            1 if row.get("locked") else 0,
            row.get("created_at") or _now(),
            row.get("updated_at") or _now(),
            json.dumps(payload, ensure_ascii=False, default=str),
        ),
    )


def upsert_position(conn: sqlite3.Connection, pos: dict, namespace: str = "live") -> None:
    mint = pos.get("mint")
    if not mint:
        return
    conn.execute(
        """
        INSERT INTO positions (
            mint, symbol, cost_sol, remaining_cost_sol, original_amount, remaining_amount,
            decimals, avg_price_sol, tp2_done, tp3_done, tp5_done, trailing_active,
            status, locked, lock_reason, lock_intent_id, namespace, updated_at, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mint) DO UPDATE SET
            symbol=excluded.symbol,
            cost_sol=excluded.cost_sol,
            remaining_cost_sol=excluded.remaining_cost_sol,
            original_amount=excluded.original_amount,
            remaining_amount=excluded.remaining_amount,
            decimals=excluded.decimals,
            avg_price_sol=excluded.avg_price_sol,
            tp2_done=excluded.tp2_done,
            tp3_done=excluded.tp3_done,
            tp5_done=excluded.tp5_done,
            trailing_active=excluded.trailing_active,
            status=excluded.status,
            locked=excluded.locked,
            lock_reason=excluded.lock_reason,
            lock_intent_id=excluded.lock_intent_id,
            namespace=excluded.namespace,
            updated_at=excluded.updated_at,
            payload_json=excluded.payload_json
        """,
        (
            mint,
            pos.get("symbol"),
            pos.get("cost_sol"),
            pos.get("remaining_cost_sol"),
            pos.get("original_amount"),
            pos.get("remaining_amount"),
            pos.get("decimals"),
            pos.get("avg_price_sol"),
            1 if pos.get("tp2_done") else 0,
            1 if pos.get("tp3_done") else 0,
            1 if pos.get("tp5_done") else 0,
            1 if pos.get("trailing_active") else 0,
            pos.get("status"),
            1 if pos.get("locked") else 0,
            pos.get("lock_reason"),
            pos.get("lock_intent_id"),
            namespace,
            _now(),
            json.dumps(pos, ensure_ascii=False, default=str),
        ),
    )


def insert_fill(conn: sqlite3.Connection, fill: dict) -> None:
    conn.execute(
        """
        INSERT INTO fills (intent_id, signature, side, mint, in_amount_raw, out_amount_raw,
                           fee_lamports, ata_rent_lamports, pnl_sol, at, payload_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fill.get("intent_id"),
            fill.get("signature"),
            fill.get("side"),
            fill.get("mint"),
            fill.get("in_amount_raw"),
            fill.get("out_amount_raw"),
            fill.get("fee_lamports"),
            fill.get("ata_rent_lamports"),
            fill.get("pnl_sol"),
            fill.get("at") or _now(),
            json.dumps(fill, ensure_ascii=False, default=str),
        ),
    )


def reserve_capital(conn: sqlite3.Connection, intent_id: str, sol_reserved: float, side: str, mint: str) -> None:
    conn.execute(
        """
        INSERT INTO reserved_capital (intent_id, side, mint, sol_reserved, status, created_at, released_at)
        VALUES (?, ?, ?, ?, 'reserved', ?, NULL)
        ON CONFLICT(intent_id) DO UPDATE SET
            sol_reserved=excluded.sol_reserved,
            status='reserved',
            released_at=NULL
        """,
        (intent_id, side, mint, float(sol_reserved), _now()),
    )


def release_capital(conn: sqlite3.Connection, intent_id: str) -> None:
    conn.execute(
        "UPDATE reserved_capital SET status = 'released', released_at = ? WHERE intent_id = ? AND status = 'reserved'",
        (_now(), intent_id),
    )


def pending_reserved_sol(conn: sqlite3.Connection) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(sol_reserved), 0) AS s FROM reserved_capital WHERE status = 'reserved'"
    ).fetchone()
    return float(row["s"] if row else 0)


def upsert_health(conn: sqlite3.Connection, name: str, ok: bool, error: str | None = None, latency_ms: float | None = None) -> None:
    now = _now()
    conn.execute(
        """
        INSERT INTO datasource_health (name, ok, last_ok_at, last_error, latency_ms, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            ok=excluded.ok,
            last_ok_at=CASE WHEN excluded.ok = 1 THEN excluded.last_ok_at ELSE datasource_health.last_ok_at END,
            last_error=excluded.last_error,
            latency_ms=excluded.latency_ms,
            updated_at=excluded.updated_at
        """,
        (name, 1 if ok else 0, now if ok else None, error, latency_ms, now),
    )


def rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def import_json_history(conn: sqlite3.Connection, positions_path: Path, trades_path: Path | None = None) -> dict:
    """Copy existing JSON books into the DB. Does not modify or delete the JSON files."""
    imported = {"positions": 0, "trades": 0}
    already = conn.execute("SELECT value FROM meta WHERE key = 'json_history_imported'").fetchone()
    if already:
        imported["skipped"] = True
        return imported
    if positions_path.exists():
        data = json.loads(positions_path.read_text())
        for mint, pos in (data.get("open") or {}).items():
            row = dict(pos)
            row["mint"] = mint
            upsert_position(conn, row, namespace="live")
            imported["positions"] += 1
        for pos in data.get("closed") or []:
            row = dict(pos)
            row.setdefault("status", "closed")
            if row.get("mint"):
                upsert_position(conn, row, namespace="live")
                imported["positions"] += 1
    if trades_path and trades_path.exists():
        for line in trades_path.read_text().splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            insert_fill(
                conn,
                {
                    "intent_id": rec.get("intent_id"),
                    "signature": rec.get("tx"),
                    "side": rec.get("side"),
                    "mint": rec.get("mint"),
                    "in_amount_raw": rec.get("tokens") if rec.get("side") == "sell" else None,
                    "out_amount_raw": rec.get("tokens") if rec.get("side") == "buy" else None,
                    "fee_lamports": rec.get("fee_lamports"),
                    "pnl_sol": rec.get("pnl_sol"),
                    "at": rec.get("ts"),
                    "imported_from": "trades.jsonl",
                    "original_record": rec,
                },
            )
            imported["trades"] += 1
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('json_history_imported', ?)",
        (_now(),),
    )
    return imported
