"""Tests for paper gap marking. Uses a temp DB, never touches live paper.db trades."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import mark_paper_gaps as mpg


def test_in_window_primary_gap():
    gap = {"from_ts": "2026-12-01 02:17:43", "to_ts": "2026-12-01 07:54:09"}
    assert mpg._in_window(mpg.parse_ts("2026-12-01T05:00:00+08:00"), gap)
    assert mpg._in_window(mpg.parse_ts("2026-12-01 02:17:43"), gap)
    assert mpg._in_window(mpg.parse_ts("2026-12-01 07:54:30"), gap)  # pad after resume
    assert not mpg._in_window(mpg.parse_ts("2026-12-01 02:10:00"), gap)
    assert not mpg._in_window(mpg.parse_ts("2026-12-01 08:00:00"), gap)


def test_mark_fills_appends_only(tmp_path):
    db = tmp_path / "paper.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE paper_fills (id INTEGER PRIMARY KEY, strategy_id TEXT, side TEXT, symbol TEXT, fill_ts TEXT, pnl_sol REAL, quote_source TEXT)"
    )
    conn.executemany(
        "INSERT INTO paper_fills VALUES (?,?,?,?,?,?,?)",
        [
            (1, "S0", "sell", "AAA", "2026-12-01T03:00:00+08:00", -0.01, "quote"),
            (2, "S2", "buy", "BBB", "2026-12-01T01:50:00+08:00", 0.0, "quote"),
            (3, "S0", "sell", "CCC", "2026-12-01T07:54:40+08:00", 0.02, "quote"),
        ],
    )
    conn.commit()
    windows = mpg.default_known_gaps()
    path = tmp_path / "marks.jsonl"
    first = mpg.mark_fills(conn, windows, path=path)
    assert {r["fill_id"] for r in first} == {1, 3}
    assert 2 not in {r["fill_id"] for r in first}
    # second run must not rewrite or duplicate
    second = mpg.mark_fills(conn, windows, path=path)
    assert second == []
    lines = path.read_text().strip().splitlines()
    assert len(lines) == 2
    conn.close()


def test_collect_does_not_use_hourly_night_ops():
    assert "night_ops.log" not in getattr(__import__("mark_paper_gaps"), "LOG_SOURCES")
