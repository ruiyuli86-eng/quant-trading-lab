"""Wall-clock heartbeat and monitor-gap detection. No AI, no transactions.

A userspace heartbeat cannot keep the Grok cloud VM scheduled. If the
hypervisor freezes or forks the VM, this process freezes too. On thaw it
detects the wall-clock gap and records it so callers can reconcile and alert.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
HEARTBEAT_DIR = ROOT / "ops" / "heartbeat"
GAPS_PATH = ROOT / "ops" / "gaps.jsonl"
# Position loop is 30s; 2 minutes without a beat is already a missed cycle.
DEFAULT_THRESHOLD_SEC = 120.0


def now_iso() -> str:
    return datetime.now(TZ).isoformat()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def beat_path(role: str) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in role)
    return HEARTBEAT_DIR / f"{safe}.json"


def write_beat(role: str, extra: dict[str, Any] | None = None) -> dict:
    payload = {
        "role": role,
        "ts": now_iso(),
        "wall": time.time(),
        "mono": time.monotonic(),
        "pid": os.getpid(),
        "extra": extra or {},
    }
    _atomic_write(beat_path(role), json.dumps(payload, ensure_ascii=False) + "\n")
    return payload


def read_beat(role: str) -> dict | None:
    path = beat_path(role)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def classify_gap(wall_delta: float, mono_delta: float, threshold: float = DEFAULT_THRESHOLD_SEC) -> str | None:
    """Return gap kind, or None if the interval is normal.

    wall_delta is the truth for "we did not monitor". If both clocks jump
    together, the hypervisor froze the VM (kvm-clock froze then caught up).
    If wall jumps far more than monotonic, the system clock was stepped.
    """
    if wall_delta < threshold:
        return None
    # Allow a little measurement skew.
    if wall_delta - mono_delta >= max(30.0, threshold / 2):
        return "clock_jump"
    return "vm_freeze_or_stall"


def detect_gap(
    prev: dict | None,
    *,
    now_wall: float | None = None,
    now_mono: float | None = None,
    threshold: float = DEFAULT_THRESHOLD_SEC,
) -> dict | None:
    if not prev or prev.get("wall") is None or prev.get("mono") is None:
        return None
    now_wall = time.time() if now_wall is None else now_wall
    now_mono = time.monotonic() if now_mono is None else now_mono
    wall_delta = now_wall - float(prev["wall"])
    mono_delta = now_mono - float(prev["mono"])
    kind = classify_gap(wall_delta, mono_delta, threshold)
    if not kind:
        return None
    return {
        "kind": kind,
        "gap_sec": round(wall_delta, 3),
        "mono_delta_sec": round(mono_delta, 3),
        "from_ts": prev.get("ts"),
        "from_wall": prev.get("wall"),
        "to_ts": datetime.fromtimestamp(now_wall, TZ).isoformat(),
        "to_wall": now_wall,
        "from_pid": prev.get("pid"),
        "threshold_sec": threshold,
    }


def record_gap(gap: dict, role: str | None = None) -> None:
    row = dict(gap)
    if role:
        row["role"] = role
    row.setdefault("recorded_at", now_iso())
    GAPS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with GAPS_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        f.flush()


def parse_log_gaps(path: Path, *, min_sec: float = 300.0, since: str | None = None) -> list[dict]:
    """Extract timestamp gaps from a text log. Used to mark interrupted samples."""
    import re

    ts_re = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
    since_dt = datetime.strptime(since, "%Y-%m-%d %H:%M:%S") if since else None
    gaps: list[dict] = []
    prev: tuple[datetime, str] | None = None
    if not path.exists():
        return gaps
    for line in path.read_text(errors="replace").splitlines():
        m = ts_re.search(line)
        if not m:
            continue
        t = datetime.strptime(m.group(1)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        if prev:
            dt = (t - prev[0]).total_seconds()
            if dt >= min_sec and (since_dt is None or prev[0] >= since_dt):
                gaps.append(
                    {
                        "source": path.name,
                        "kind": "log_gap",
                        "from_ts": prev[0].strftime("%Y-%m-%d %H:%M:%S"),
                        "to_ts": t.strftime("%Y-%m-%d %H:%M:%S"),
                        "gap_sec": dt,
                    }
                )
        prev = (t, line)
    return gaps


class Tracker:
    def __init__(self, role: str, threshold: float = DEFAULT_THRESHOLD_SEC):
        self.role = role
        self.threshold = threshold
        self.prev = read_beat(role)

    def checkpoint(self, extra: dict[str, Any] | None = None) -> dict | None:
        gap = detect_gap(self.prev, threshold=self.threshold)
        self.prev = write_beat(self.role, extra)
        if gap:
            gap["role"] = self.role
            record_gap(gap, role=self.role)
        return gap
