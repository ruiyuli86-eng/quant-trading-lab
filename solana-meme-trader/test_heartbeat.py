"""Unit tests for heartbeat gap detection. No network, no wallet."""
from __future__ import annotations

import json
import time
from pathlib import Path

import heartbeat


def test_classify_normal_interval():
    assert heartbeat.classify_gap(35.0, 35.0, threshold=120) is None
    assert heartbeat.classify_gap(119.0, 119.0, threshold=120) is None


def test_classify_vm_freeze_both_clocks_jump():
    # 5h37m freeze: wall and monotonic both jump together (kvm-clock).
    gap = 5 * 3600 + 37 * 60
    assert heartbeat.classify_gap(gap, gap, threshold=120) == "vm_freeze_or_stall"
    assert heartbeat.classify_gap(180.0, 179.5, threshold=120) == "vm_freeze_or_stall"


def test_classify_clock_jump_wall_only():
    assert heartbeat.classify_gap(400.0, 1.0, threshold=120) == "clock_jump"


def test_detect_gap_from_prev_beat(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat, "HEARTBEAT_DIR", tmp_path)
    monkeypatch.setattr(heartbeat, "GAPS_PATH", tmp_path / "gaps.jsonl")
    prev = {"ts": "2026-12-01T02:17:43+08:00", "wall": 1_000.0, "mono": 100.0, "pid": 1}
    gap = heartbeat.detect_gap(prev, now_wall=1_000.0 + 336.4 * 60, now_mono=100.0 + 336.4 * 60)
    assert gap is not None
    assert gap["kind"] == "vm_freeze_or_stall"
    assert abs(gap["gap_sec"] - 336.4 * 60) < 0.01
    assert heartbeat.detect_gap(prev, now_wall=1_030.0, now_mono=130.0) is None
    assert heartbeat.detect_gap(None) is None


def test_tracker_records_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat, "HEARTBEAT_DIR", tmp_path)
    monkeypatch.setattr(heartbeat, "GAPS_PATH", tmp_path / "gaps.jsonl")
    t = heartbeat.Tracker("daemon_test", threshold=120)
    first = t.checkpoint({"ok": True})
    assert first is None
    # Pretend the last beat was hours ago on both clocks.
    t.prev["wall"] -= 400
    t.prev["mono"] -= 400
    gap = t.checkpoint()
    assert gap is not None
    assert gap["kind"] == "vm_freeze_or_stall"
    rows = (tmp_path / "gaps.jsonl").read_text().strip().splitlines()
    assert len(rows) == 1
    rec = json.loads(rows[0])
    assert rec["role"] == "daemon_test"
    assert rec["gap_sec"] >= 400
    beat = json.loads((tmp_path / "daemon_test.json").read_text())
    assert beat["role"] == "daemon_test"
    assert beat["pid"] > 0
