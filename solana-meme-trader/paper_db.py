"""SQLite WAL store for PAPER simulation only. Never writes live JSON or trader.db."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import paper_config as cfg

TZ = ZoneInfo("Asia/Shanghai")
SCHEMA = Path(__file__).resolve().parent / "paper_schema.sql"


def _now() -> str:
    return datetime.now(TZ).isoformat()


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or cfg.PAPER_DB)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(path: Path | None = None) -> sqlite3.Connection:
    conn = connect(path)
    conn.executescript(SCHEMA.read_text())
    return conn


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


def rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def upsert_health(conn: sqlite3.Connection, name: str, ok: bool, error: str | None = None, latency_ms: float | None = None) -> None:
    now = _now()
    existing = conn.execute("SELECT success_count, fail_count FROM datasource_health WHERE name = ?", (name,)).fetchone()
    succ = int(existing["success_count"] if existing else 0) + (1 if ok else 0)
    fail = int(existing["fail_count"] if existing else 0) + (0 if ok else 1)
    conn.execute(
        """
        INSERT INTO datasource_health (name, ok, last_ok_at, last_error, latency_ms, success_count, fail_count, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            ok=excluded.ok,
            last_ok_at=CASE WHEN excluded.ok=1 THEN excluded.last_ok_at ELSE datasource_health.last_ok_at END,
            last_error=excluded.last_error,
            latency_ms=excluded.latency_ms,
            success_count=excluded.success_count,
            fail_count=excluded.fail_count,
            updated_at=excluded.updated_at
        """,
        (name, 1 if ok else 0, now if ok else None, error, latency_ms, succ, fail, now),
    )


def seed_accounts(conn: sqlite3.Connection) -> None:
    now = _now()
    for sid, meta in cfg.STRATEGY_META.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO paper_accounts (
                strategy_id, name, variant, initial_sol, cash_sol, reserved_sol,
                realized_pnl_sol, fees_sol, buys, sells, daily_date, daily_realized_pnl_sol,
                circuit_breaker, lifecycle, created_at, updated_at, payload_json
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, 0, 0, 'paper', ?, ?, ?)
            """,
            (
                sid,
                meta["name"],
                meta.get("exit_profile"),
                cfg.INITIAL_SOL,
                cfg.INITIAL_SOL,
                datetime.now(TZ).strftime("%Y-%m-%d"),
                now,
                now,
                json.dumps({"experimental": bool(meta.get("experimental")), "entry_of": meta.get("entry_of")}, ensure_ascii=False),
            ),
        )


def insert_signal(conn: sqlite3.Connection, rec: dict) -> int:
    cur = conn.execute(
        """
        INSERT INTO paper_signals (
            strategy_id, variant, mint, symbol, side, action, status, reason, reject_stage,
            signal_ts, quote_ts, exec_delay_ms, quoted_in_raw, quoted_out_raw, price_impact_pct,
            fee_estimate_sol, priority_fee_lamports, ata_rent_lamports, confidence, resonance, payload_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            rec.get("strategy_id"), rec.get("variant"), rec.get("mint"), rec.get("symbol"),
            rec.get("side"), rec.get("action"), rec.get("status"), rec.get("reason"),
            rec.get("reject_stage"), rec.get("signal_ts") or _now(), rec.get("quote_ts"),
            rec.get("exec_delay_ms"), rec.get("quoted_in_raw"), rec.get("quoted_out_raw"),
            rec.get("price_impact_pct"), rec.get("fee_estimate_sol"), rec.get("priority_fee_lamports"),
            rec.get("ata_rent_lamports"), rec.get("confidence"), rec.get("resonance"),
            json.dumps(rec.get("payload") or {}, ensure_ascii=False, default=str),
        ),
    )
    return int(cur.lastrowid)


def insert_fill(conn: sqlite3.Connection, rec: dict) -> int:
    cur = conn.execute(
        """
        INSERT INTO paper_fills (
            strategy_id, signal_id, side, mint, symbol, in_amount_raw, out_amount_raw,
            in_sol, out_sol, fee_sol, ata_rent_sol, priority_fee_sol, price_impact_pct,
            avg_price_sol, pnl_sol, quote_source, signal_ts, quote_ts, fill_ts, exec_delay_ms, payload_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            rec.get("strategy_id"), rec.get("signal_id"), rec.get("side"), rec.get("mint"), rec.get("symbol"),
            rec.get("in_amount_raw"), rec.get("out_amount_raw"), rec.get("in_sol"), rec.get("out_sol"),
            rec.get("fee_sol"), rec.get("ata_rent_sol"), rec.get("priority_fee_sol"), rec.get("price_impact_pct"),
            rec.get("avg_price_sol"), rec.get("pnl_sol"), rec.get("quote_source"), rec.get("signal_ts"),
            rec.get("quote_ts"), rec.get("fill_ts") or _now(), rec.get("exec_delay_ms"),
            json.dumps(rec.get("payload") or {}, ensure_ascii=False, default=str),
        ),
    )
    return int(cur.lastrowid)
