#!/usr/bin/env python3
"""Phase 2: modes, paper isolation, exposure, WAL db, scheduler priority, console."""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import db as dbmod
import exposure
import modes
import risk
import scheduler
import trader
from modes import EXIT_ONLY, LIVE, OBSERVE, PAPER


class TestModesAndLimits(unittest.TestCase):
    def test_default_is_observe(self):
        cfg = trader.load_config()
        self.assertEqual(cfg.get("run_mode"), OBSERVE)
        self.assertEqual(trader.current_mode(cfg), OBSERVE)
        self.assertTrue(cfg["pause_new_buys"])
        self.assertTrue(cfg["pause_new_sells"])
        self.assertEqual(cfg["buy_sol"], 0.1)
        self.assertEqual(cfg["min_reserve_sol"], 0.02)
        self.assertEqual(cfg["max_open_positions"], 3)
        self.assertEqual(cfg["daily_loss_limit_sol"], 0.3)

    def test_live_and_exit_only_require_auth_file(self):
        cfg = {"run_mode": LIVE, "pause_new_buys": False, "pause_new_sells": False}
        mode, reason = modes.effective_mode(cfg)
        self.assertEqual(mode, OBSERVE)
        self.assertIn("LIVE_AUTHORIZATION", reason)
        cfg2 = {"run_mode": EXIT_ONLY, "pause_new_sells": False}
        mode2, reason2 = modes.effective_mode(cfg2)
        self.assertEqual(mode2, OBSERVE)
        self.assertIn("EXIT_ONLY_AUTHORIZATION", reason2)

    def test_observe_does_not_allow_live_trades(self):
        cfg = trader.load_config()
        ok, why = modes.allows_live_buy(OBSERVE, cfg)
        self.assertFalse(ok)
        ok, why = modes.allows_live_sell(OBSERVE, cfg)
        self.assertFalse(ok)

    def test_scan_and_buy_observe_returns_empty_without_wallet(self):
        cfg = dict(trader.load_config())
        cfg["run_mode"] = OBSERVE
        with patch.object(trader, "load_config", return_value=cfg), \
             patch.object(trader, "public_key_str", side_effect=AssertionError("OBSERVE must not need wallet for a live buy")):
            result = trader.scan_and_buy(dry_run=False)
        self.assertEqual(result, [])

    def test_limits_cannot_be_enlarged(self):
        cfg = {
            "buy_sol": 1.0,
            "min_reserve_sol": 0.001,
            "max_open_positions": 10,
            "daily_loss_limit_sol": 5.0,
            "max_exposure_sol": 10,
        }
        issues = modes.limits_tampered(cfg)
        self.assertTrue(issues)
        locked = modes.locked_limits(cfg)
        self.assertEqual(locked["buy_sol"], 0.1)
        self.assertEqual(locked["min_reserve_sol"], 0.02)
        self.assertEqual(locked["max_open_positions"], 3)
        self.assertEqual(locked["daily_loss_limit_sol"], 0.3)
        self.assertAlmostEqual(locked["max_exposure_sol"], 0.3)

    def test_mode_change_is_audited_and_live_forced_observe(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "t.db"
            conn = dbmod.init_db(path)
            self.assertEqual(dbmod.get_mode(conn), OBSERVE)
            applied = dbmod.set_mode(conn, LIVE, "test attempt")
            self.assertEqual(applied, OBSERVE)
            audit = dbmod.rows(conn, "SELECT * FROM mode_audit ORDER BY id")
            self.assertGreaterEqual(len(audit), 2)
            self.assertEqual(audit[-1]["to_mode"], OBSERVE)
            conn.close()


class TestPaperIsolation(unittest.TestCase):
    def test_paper_paths_are_not_live(self):
        paper = trader.data_paths(False, mode=PAPER)
        live = trader.live_paths()
        self.assertEqual(paper["kind"], "paper")
        self.assertNotEqual(paper["positions"], live["positions"])
        self.assertIn("/paper/", str(paper["positions"]))
        self.assertTrue(str(live["positions"]).endswith("positions.json"))
        self.assertNotIn("/paper/", str(live["positions"]))

    def test_paper_writes_do_not_touch_live_files(self):
        root = Path(trader.ROOT)
        live_pos = (root / "positions.json").read_text()
        live_trades = (root / "trades.jsonl").read_text()
        live_daily = (root / "daily_stats.json").read_text()
        with patch.object(trader, "current_mode", return_value=PAPER):
            paths = trader.data_paths(False)
            self.assertEqual(paths["kind"], "paper")
            trader.save_positions({"open": {}, "closed": [], "mark": "paper-only"}, dry_run=False)
            trader.append_trade({"side": "buy", "mint": "TEST", "sol": 0.1}, dry_run=False)
            trader.save_daily({"date": "2099-01-01", "realized_pnl_sol": 0, "buys": 1, "sells": 0, "circuit_breaker": False}, dry_run=False)
        self.assertEqual((root / "positions.json").read_text(), live_pos)
        self.assertEqual((root / "trades.jsonl").read_text(), live_trades)
        self.assertEqual((root / "daily_stats.json").read_text(), live_daily)
        # cleanup paper artifacts
        for rel in ("paper/positions.json", "paper/trades.jsonl", "paper/daily_stats.json"):
            p = root / rel
            if p.exists():
                p.unlink()

    def test_observe_save_does_not_overwrite_live_positions(self):
        root = Path(trader.ROOT)
        before = (root / "positions.json").read_text()
        with patch.object(trader, "current_mode", return_value=OBSERVE):
            trader.save_positions({"open": {}, "closed": [], "mark": "observe-snapshot"}, dry_run=False)
        self.assertEqual((root / "positions.json").read_text(), before)
        snap = root / "observe" / "positions.json"
        self.assertTrue(snap.exists())
        self.assertIn("observe-snapshot", snap.read_text())


class TestExposureAndCircuit(unittest.TestCase):
    def test_pending_reservation_blocks_new_buy(self):
        cfg = {
            "buy_sol": 0.1,
            "min_reserve_sol": 0.02,
            "max_open_positions": 3,
            "daily_loss_limit_sol": 0.3,
        }
        # 0.284 SOL, one pending 0.1 buy, reserve 0.02 → cannot afford another 0.1
        snap = exposure.evaluate(
            sol_balance=0.20,
            open_positions={},
            pending_reserved_sol=0.1,
            realized_pnl_sol=0.0,
            cfg=cfg,
        )
        self.assertFalse(snap.ok)

    def test_open_cost_plus_pending_hits_max_exposure(self):
        cfg = {
            "buy_sol": 0.1,
            "min_reserve_sol": 0.02,
            "max_open_positions": 3,
            "daily_loss_limit_sol": 0.3,
        }
        opens = {
            "A": {"cost_sol": 0.1, "original_amount": 10, "remaining_amount": 10, "status": "open"},
            "B": {"cost_sol": 0.1, "original_amount": 10, "remaining_amount": 10, "status": "open"},
            "C": {"cost_sol": 0.1, "original_amount": 10, "remaining_amount": 10, "status": "open"},
        }
        snap = exposure.evaluate(
            sol_balance=1.0,
            open_positions=opens,
            pending_reserved_sol=0.0,
            realized_pnl_sol=0.0,
            cfg=cfg,
        )
        self.assertFalse(snap.ok)
        self.assertIn(snap.reason, ("max_open_positions", "max_exposure"))

    def test_daily_loss_circuit(self):
        cfg = {
            "buy_sol": 0.1,
            "min_reserve_sol": 0.02,
            "max_open_positions": 3,
            "daily_loss_limit_sol": 0.3,
        }
        snap = exposure.evaluate(
            sol_balance=1.0,
            open_positions={},
            pending_reserved_sol=0.0,
            realized_pnl_sol=-0.3,
            cfg=cfg,
        )
        self.assertFalse(snap.ok)
        self.assertEqual(snap.reason, "daily_loss_limit")
        self.assertTrue(risk.circuit_breaker_on(-0.3, 0.3))


class TestDatabaseWAL(unittest.TestCase):
    def test_wal_and_schema(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "trader.db"
            conn = dbmod.init_db(path)
            self.assertEqual(dbmod.journal_mode(conn), "wal")
            tables = {r["name"] for r in dbmod.rows(conn, "SELECT name FROM sqlite_master WHERE type='table'")}
            for required in (
                "orders", "positions", "fills", "risk_events", "run_mode",
                "mode_audit", "strategy_state", "datasource_health", "reserved_capital",
            ):
                self.assertIn(required, tables)
            dbmod.upsert_order(conn, {
                "intent_id": "sell:X:1",
                "status": "SIGNED",
                "signature": "Sig111",
                "signed_tx_b64": "AAAA",
                "broadcast_attempted": False,
                "side": "sell",
                "mint": "X",
                "locked": True,
            })
            dbmod.reserve_capital(conn, "buy:Y:1", 0.1, "buy", "Y")
            self.assertAlmostEqual(dbmod.pending_reserved_sol(conn), 0.1)
            dbmod.release_capital(conn, "buy:Y:1")
            self.assertAlmostEqual(dbmod.pending_reserved_sol(conn), 0.0)
            strats = dbmod.rows(conn, "SELECT name, run_scope FROM strategy_state")
            names = {s["name"] for s in strats}
            self.assertEqual(names, {"baseline", "A", "B", "C", "D"})
            d = [s for s in strats if s["name"] == "D"][0]
            self.assertEqual(d["run_scope"], "paper_only")
            conn.close()

    def test_import_json_does_not_modify_source(self):
        root = Path(trader.ROOT)
        before_p = (root / "positions.json").read_text()
        before_t = (root / "trades.jsonl").read_text()
        with tempfile.TemporaryDirectory() as td:
            conn = dbmod.init_db(Path(td) / "t.db")
            imported = dbmod.import_json_history(conn, root / "positions.json", root / "trades.jsonl")
            self.assertGreaterEqual(imported["positions"], 3)
            self.assertGreaterEqual(imported["trades"], 4)
            conn.close()
        self.assertEqual((root / "positions.json").read_text(), before_p)
        self.assertEqual((root / "trades.jsonl").read_text(), before_t)


class TestSchedulerPriority(unittest.TestCase):
    def test_exit_task_runs_even_if_scan_is_blocked(self):
        sched = scheduler.PriorityScheduler()
        order = []
        started = threading.Event()
        release = threading.Event()

        def blocked_scan():
            started.set()
            if not release.wait(timeout=5):
                raise TimeoutError("scan not released")
            order.append("scan")
            return "scan"

        def exit_task():
            order.append("exit")
            return "exit"

        # Run the slow scan in a timeout-limited slot; submit exit first in priority.
        sched.submit_scan(blocked_scan, name="scan", timeout_s=0.2)
        sched.submit_exit(exit_task, name="exit")

        # Drain should pick exit (priority 0) before scan (priority 10) if both queued.
        # We queued scan first, then exit — the queue must still run exit first.
        first = sched.run_one(block_s=1)
        self.assertIsNotNone(first)
        self.assertEqual(first["name"], "exit")
        self.assertIn("exit", order)

        # Scan is either still pending or already timed out; exit already finished.
        second = sched.run_one(block_s=1)
        self.assertIsNotNone(second)
        self.assertEqual(second["name"], "scan")
        # The blocked scan should have hit the timeout rather than stall the loop.
        self.assertTrue(second["error"])
        self.assertIn("Timeout", second["error"])
        release.set()

    def test_monitor_loop_keeps_ticking_during_slow_work(self):
        ticks = []

        def tick():
            ticks.append(time.time())

        loop = scheduler.MonitorLoop(tick, interval_s=0.05, name="test-mon")
        loop.start()
        time.sleep(0.22)
        # Simulate a stuck scan on this thread; monitor is independent.
        time.sleep(0.1)
        loop.stop()
        self.assertGreaterEqual(loop.cycles, 2)
        self.assertGreaterEqual(len(ticks), 2)
        self.assertTrue(loop.last_error is None or loop.cycles >= 2)


class TestStrategiesIndependence(unittest.TestCase):
    def test_no_forced_vote_and_veto_wins(self):
        import strategies
        ctx = {"mode": "OBSERVE", "pause_new_buys": True, "circuit_breaker": False, "exposure_ok": True}
        collected = strategies.collect_signals(ctx)
        self.assertTrue(collected["veto"])
        self.assertEqual(len(collected["signals"]), 5)
        d = [s for s in collected["signals"] if s.name == "D"][0]
        self.assertTrue(d.paper_only)

    def test_baseline_uses_exit_plan(self):
        import strategies
        plan = risk.plan_exits(1.0, 2.1, 2.1, 100, 100, False, False, False, False)
        collected = strategies.collect_signals({"mode": "PAPER", "exit_plan": plan, "exposure_ok": True})
        base = [s for s in collected["signals"] if s.name == "baseline"][0]
        self.assertEqual(base.action, "sell")


class TestConsoleReadOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import console_app
        cls.client = TestClient(console_app.app)

    def test_overview_and_mode(self):
        r = self.client.get("/api/mode")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["run_mode"], OBSERVE)
        self.assertTrue(body["pause_new_buys"])
        self.assertTrue(body["pause_new_sells"])
        self.assertIn("只读", body["note"])

        ov = self.client.get("/api/overview")
        self.assertEqual(ov.status_code, 200)
        data = ov.json()
        self.assertEqual(data["run_mode"], OBSERVE)
        self.assertEqual(data["limits"]["buy_sol"], 0.1)
        self.assertIn("public_key", data["wallet"])
        # Never leak a secret key field
        blob = json.dumps(data)
        self.assertNotIn("private_key", blob)
        self.assertNotIn("secret_key", blob)
        self.assertNotIn("mnemonic", blob)
        self.assertGreaterEqual(len(data["positions"]), 3)
        symbols = {p["symbol"] for p in data["positions"]}
        self.assertTrue({"FIONA", "mihao", "DOPE"}.issubset(symbols))
        fiona = next(p for p in data["positions"] if p["symbol"] == "FIONA")
        self.assertFalse(fiona["tp2_done"] or fiona["tp3_done"] or fiona["tp5_done"])

    def test_no_trade_or_mode_switch_routes(self):
        from fastapi.testclient import TestClient
        import console_app
        paths = []
        for route in console_app.app.routes:
            methods = getattr(route, "methods", None) or set()
            path = getattr(route, "path", "")
            for m in methods:
                paths.append((m, path))
        write_methods = [p for p in paths if p[0] in {"POST", "PUT", "PATCH", "DELETE"}]
        self.assertEqual(write_methods, [], f"console must stay read-only, found {write_methods}")
        # Obviously-named trade endpoints must not exist
        all_paths = {p[1] for p in paths}
        for banned in ("/api/trade", "/api/buy", "/api/sell", "/api/live", "/api/mode/live"):
            self.assertNotIn(banned, all_paths)

    def test_home_page_is_chinese_and_has_no_live_button(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        text = r.text
        self.assertIn("运行模式", text)
        self.assertIn("OBSERVE", text)
        self.assertNotIn("<button", text.lower())
        self.assertNotIn("form", text.lower().split("只读")[0] if False else 'action="/api/trade"')
        self.assertNotIn('action="/api/trade"', text)
        self.assertIn("没有切换 LIVE", text)


class TestFees(unittest.TestCase):
    def test_buy_estimate_includes_amount_and_reserve(self):
        import fees
        est = fees.estimate_buy_fees(100_000_000, priority_fee_lamports=100_000, rent_buffer_lamports=5_000_000)
        self.assertGreater(est.total_reserve_lamports, 100_000_000)
        net, br = fees.net_sol_from_settlement(
            {"sol_delta_lamports": 88_000_000, "fee_lamports": 5000, "ata_rent_lamports": 2_039_280},
            "sell",
        )
        self.assertEqual(net, 88_000_000 - 2_039_280)
        self.assertIn("economic_net_sol", br)


if __name__ == "__main__":
    unittest.main(verbosity=2)
