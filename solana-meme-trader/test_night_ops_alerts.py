"""evaluate_alerts must not treat RPC failures as pause_new_buys_off."""
from __future__ import annotations

import json
import sqlite3

import night_ops


def _conn(tmp_path):
    db = tmp_path / "ops.db"
    # reuse init against the temp path
    old = night_ops.OPS_DB
    night_ops.OPS_DB = db
    night_ops.ALERTS = tmp_path / "ALERTS.md"
    conn = night_ops.init_ops()
    return conn, old


def test_rpc_error_does_not_flag_pause_off(tmp_path, monkeypatch):
    conn, old = _conn(tmp_path)
    try:
        live = {
            "error": "RpcError: timeout",
            "trace": "x",
            # config keys present because snapshot now fills them first
            "pause_new_buys": True,
            "mode": "EXIT_ONLY",
            "ok_buy": False,
            "live_auth_present": False,
            "chain_ok": False,
        }
        raised = night_ops.evaluate_alerts(conn, {"paper_sim_alive": True, "exit_daemon_alive": True}, live)
        assert "pause_new_buys_off" not in raised
        assert "unauthorized_live_buy_enabled" not in raised
        assert "live_snapshot_error" in raised
    finally:
        conn.close()
        night_ops.OPS_DB = old


def test_missing_pause_key_legacy_error_dict(tmp_path):
    conn, old = _conn(tmp_path)
    try:
        live = {"error": "RpcError: timeout", "trace": "x"}
        raised = night_ops.evaluate_alerts(conn, {"paper_sim_alive": True, "exit_daemon_alive": True}, live)
        assert "pause_new_buys_off" not in raised
    finally:
        conn.close()
        night_ops.OPS_DB = old


def test_true_pause_off_still_alerts(tmp_path):
    conn, old = _conn(tmp_path)
    try:
        live = {
            "pause_new_buys": False,
            "mode": "EXIT_ONLY",
            "ok_buy": False,
            "live_auth_present": False,
            "chain_ok": True,
        }
        raised = night_ops.evaluate_alerts(conn, {"paper_sim_alive": True, "exit_daemon_alive": True}, live)
        assert "pause_new_buys_off" in raised
    finally:
        conn.close()
        night_ops.OPS_DB = old
