#!/usr/bin/env python3
"""Consistent SQLite snapshots (backup API). Never copy a live WAL database byte-for-byte."""
from __future__ import annotations

import sqlite3
from pathlib import Path


def backup_sqlite(src: Path, dst: Path) -> dict:
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        raise FileNotFoundError(str(src))
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    return {"src": str(src), "dst": str(dst), "bytes": dst.stat().st_size}


def backup_json_copy(src: Path, dst: Path) -> dict | None:
    src = Path(src)
    dst = Path(dst)
    if not src.exists():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dst)
    return {"src": str(src), "dst": str(dst), "bytes": len(data)}
