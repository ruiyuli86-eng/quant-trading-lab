#!/usr/bin/env python3
"""Mark paper fills that fall inside monitor-gap windows.

Never rewrites paper_fills / paper_accounts. Writes a parallel JSONL file.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import heartbeat

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
MARKS_PATH = ROOT / "paper" / "interrupted_samples.jsonl"
KNOWN_GAPS_PATH = ROOT / "ops" / "known_gaps.json"
PAPER_DB = ROOT / "paper" / "paper.db"
# Fills in the first minute after thaw may use stale time-based exits.
AFTER_RESUME_PAD_SEC = 60.0
MIN_GAP_SEC = 300.0
SINCE = "2026-12-01 02:08:00"


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("T", " ", 1))
        if t.tzinfo is None:
            t = t.replace(tzinfo=TZ)
        return t
    except Exception:
        try:
            return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
        except Exception:
            return None


def default_known_gaps() -> list[dict]:
    """The 02:17-07:54 Asia/Shanghai primary window, plus same-night follow-ups from logs."""
    return [
        {
            "source": "trader.log",
            "kind": "log_gap",
            "from_ts": "2026-12-01 02:17:43",
            "to_ts": "2026-12-01 07:54:09",
            "gap_sec": 336.4 * 60,
            "note": "primary EXIT_ONLY position-monitor gap",
        }
    ]


# High-frequency logs only. night_ops.log is hourly by design and must not be scanned.
LOG_SOURCES = ("trader.log", "paper_sim.log", "exit_only_supervisor.log")


def collect_gap_windows() -> list[dict]:
    windows = default_known_gaps()
    for name in LOG_SOURCES:
        windows.extend(heartbeat.parse_log_gaps(ROOT / name, min_sec=MIN_GAP_SEC, since=SINCE))
    # de-dupe by from/to/source
    seen = set()
    out = []
    for g in windows:
        key = (g.get("source"), g.get("from_ts"), g.get("to_ts"))
        if key in seen:
            continue
        seen.add(key)
        out.append(g)
    out.sort(key=lambda g: g.get("from_ts") or "")
    return out


def _in_window(ts: datetime, gap: dict) -> bool:
    a = parse_ts(str(gap["from_ts"]))
    b = parse_ts(str(gap["to_ts"]))
    if not a or not b or ts is None:
        return False
    if a.tzinfo is None:
        a = a.replace(tzinfo=TZ)
    if b.tzinfo is None:
        b = b.replace(tzinfo=TZ)
    pad = timedelta(seconds=AFTER_RESUME_PAD_SEC)
    return a <= ts <= (b + pad)


def load_existing_ids(path: Path = MARKS_PATH) -> set[int]:
    ids: set[int] = set()
    if not path.exists():
        return ids
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            if row.get("fill_id") is not None:
                ids.add(int(row["fill_id"]))
        except Exception:
            continue
    return ids


def mark_fills(conn: sqlite3.Connection, windows: list[dict], path: Path = MARKS_PATH) -> list[dict]:
    existing = load_existing_ids(path)
    rows = conn.execute(
        "SELECT id, strategy_id, side, symbol, fill_ts, pnl_sol, quote_source FROM paper_fills ORDER BY id"
    ).fetchall()
    new_rows: list[dict] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in rows:
            fid = int(r[0])
            if fid in existing:
                continue
            ts = parse_ts(r[4])
            if not ts:
                continue
            hit = next((g for g in windows if _in_window(ts, g)), None)
            if not hit:
                continue
            rec = {
                "fill_id": fid,
                "strategy_id": r[1],
                "side": r[2],
                "symbol": r[3],
                "fill_ts": r[4],
                "pnl_sol": r[5],
                "quote_source": r[6],
                "gap_source": hit.get("source"),
                "gap_from": hit.get("from_ts"),
                "gap_to": hit.get("to_ts"),
                "gap_sec": hit.get("gap_sec"),
                "reason": "monitor_gap_not_continuous_sample",
            }
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            new_rows.append(rec)
            existing.add(fid)
    return new_rows


def marked_fill_ids(path: Path = MARKS_PATH) -> set[int]:
    return load_existing_ids(path)


def save_windows(windows: list[dict], path: Path = KNOWN_GAPS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(windows, ensure_ascii=False, indent=2, default=str) + "\n")


def main() -> int:
    windows = collect_gap_windows()
    save_windows(windows)
    if not PAPER_DB.exists():
        print(json.dumps({"windows": len(windows), "marked": 0, "error": "no paper.db"}))
        return 0
    conn = sqlite3.connect(str(PAPER_DB))
    try:
        new_rows = mark_fills(conn, windows)
    finally:
        conn.close()
    print(
        json.dumps(
            {
                "windows": len(windows),
                "newly_marked": len(new_rows),
                "total_marked": len(marked_fill_ids()),
                "marks_path": str(MARKS_PATH),
                "windows_path": str(KNOWN_GAPS_PATH),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
