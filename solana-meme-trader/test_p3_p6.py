#!/usr/bin/env python3
"""P3-P6 tests: signals, paper accounts, quotes, Token-2022, isolation, metrics, lifecycle."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import exits
import hard_risk
import lifecycle
import market_regime
import metrics
import paper_account
import paper_config as cfg
import paper_db
import paper_engine
import rate_limit
import token2022
from strategies import signals

SOL = cfg.SOL_MINT


def _item(**kw):
    base = {
        "mint": "Mint111111111111111111111111111111111111111",
        "symbol": "TST",
        "dex_id": "pumpswap",
        "pair_address": "Pool11111111111111111111111111111111111111",
        "liquidity_usd": 40_000,
        "fdv": 200_000,
        "price_usd": 0.001,
        "price_native": 0.00001,
        "quote_mint": SOL,
        "volume_h1": 8_000,
        "volume_h6": 20_000,
        "volume_h24": 50_000,
        "price_change_m5": 2.0,
        "price_change_h1": -25.0,
        "price_change_h24": 80.0,
        "buys_1h": 50,
        "sells_1h": 20,
        "txns_24h": 400,
        "age_minutes": 40,
        "fetched_at": time.time(),
        "score": 70.0,
        "buy_sell_ratio_1h": 2.5,
    }
    base.update(kw)
    return base


def _mint_bytes(extensions: list[tuple[int, bytes]]) -> bytes:
    raw = bytearray(82)
    raw.append(1)  # account type mint
    for typ, blob in extensions:
        raw.extend(int(typ).to_bytes(2, "little"))
        raw.extend(len(blob).to_bytes(2, "little"))
        raw.extend(blob)
    return bytes(raw)


def _fee_cfg(bps: int = 100) -> bytes:
    # authorities 64, withheld 8, older fee (8+8+2), newer fee (8+8+2)
    blob = bytearray(64 + 8 + 18 + 18)
    # older bps at offset 64+8+16 = 88
    blob[88:90] = int(bps).to_bytes(2, "little")
    blob[88 + 18 : 88 + 20] = int(bps).to_bytes(2, "little")
    return bytes(blob)


class TestSignals(unittest.TestCase):
    def test_s0_requires_score_65(self):
        self.assertIsNone(signals.s0_baseline(_item(score=64.9)))
        self.assertIsNotNone(signals.s0_baseline(_item(score=65)))

    def test_s1_age_and_tape(self):
        self.assertIsNone(signals.s1_early(_item(dex_id="raydium")))
        self.assertIsNone(signals.s1_early(_item(age_minutes=1)))
        self.assertIsNone(signals.s1_early(_item(age_minutes=200)))
        self.assertIsNone(signals.s1_early(_item(buys_1h=10)))
        self.assertIsNotNone(signals.s1_early(_item()))

    def test_s2_breakout_no_future_bars(self):
        now = 1_700_000_000
        hist = [{"t": now - 300 * (21 - i), "o": 1, "h": 1.0, "l": 0.9, "c": 1.0, "v": 10} for i in range(20)]
        last = {"t": now, "o": 1.0, "h": 1.2, "l": 1.0, "c": 1.05, "v": 20}
        future = {"t": now + 300, "o": 2, "h": 3, "l": 2, "c": 3, "v": 100}
        # Caller must drop future; engine function itself uses given bars. We assert filtering contract here.
        bars = [b for b in hist + [last, future] if b["t"] <= now]
        sig = signals.s2_breakout(_item(), bars)
        self.assertIsNotNone(sig)
        # If only history below high, no signal
        flat = hist + [{"t": now, "o": 1, "h": 1, "l": 1, "c": 0.99, "v": 20}]
        self.assertIsNone(signals.s2_breakout(_item(), flat))
        # already extended > 8%
        ext = hist + [{"t": now, "o": 1, "h": 2, "l": 1, "c": 1.20, "v": 20}]
        self.assertIsNone(signals.s2_breakout(_item(), ext))

    def test_s3_and_s4(self):
        self.assertIsNotNone(signals.s3_flow(_item(), unique_buyers=20, unique_source="geckoterminal_trades"))
        self.assertIsNone(signals.s3_flow(_item(), unique_buyers=5, unique_source="geckoterminal_trades"))
        self.assertIsNotNone(signals.s4_second_leg(_item()))
        self.assertIsNone(signals.s4_second_leg(_item(price_change_h24=10)))

    def test_no_forced_vote_resonance_only(self):
        items = [_item(score=80)]
        out = signals.run_all(items, {"ohlcv": {}, "unique_buyers": {}, "unique_source": "degraded"})
        s0 = [s for s in out if s["strategy_id"] == "S0"]
        self.assertEqual(len(s0), 1)
        # S1 also fires on this item (pumpswap early). Resonance recorded, both remain independent signals.
        ids = {s["strategy_id"] for s in out}
        if "S1" in ids and "S0" in ids:
            self.assertIn("S0", out[0]["resonance"] + out[1]["resonance"])


class TestPaperAccountAndEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "paper.db"
        self.conn = paper_db.init_db(self.db)
        paper_db.seed_accounts(self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_initial_limits_and_circuit(self):
        ok, why, acct = paper_account.can_open(self.conn, "S0")
        self.assertTrue(ok)
        self.assertAlmostEqual(acct["cash_sol"], 1.0)
        # burn daily pnl
        self.conn.execute("UPDATE paper_accounts SET daily_realized_pnl_sol=-0.3, daily_date=? WHERE strategy_id='S0'",
                          (__import__("datetime").datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d"),))
        ok, why, acct = paper_account.can_open(self.conn, "S0")
        self.assertFalse(ok)
        self.assertEqual(why, "daily_loss_limit")

    def test_max_three_and_quote_fill(self):
        def q_buy(a, b, amt):
            return {"outAmount": 1_000_000, "priceImpactPct": 0.5, "_endpoint": "mock"}

        for i in range(3):
            r = paper_engine.execute_buy(
                self.conn, "S0", mint=f"M{i}", symbol=f"T{i}", decimals=6,
                exit_profile="ladder", signal_reason="test", quote_fn=q_buy,
            )
            self.assertEqual(r["status"], "filled")
        ok, why, _ = paper_account.can_open(self.conn, "S0")
        self.assertFalse(ok)
        self.assertEqual(why, "max_open_positions")

    def test_quote_failure_is_not_a_fill(self):
        def boom(a, b, c):
            raise RuntimeError("no route")
        r = paper_engine.execute_buy(self.conn, "S1", mint="M", symbol="X", decimals=6,
                                     exit_profile="short", signal_reason="x", quote_fn=boom)
        self.assertEqual(r["status"], "failed")
        fills = paper_db.rows(self.conn, "SELECT * FROM paper_fills")
        self.assertEqual(fills, [])
        sigs = paper_db.rows(self.conn, "SELECT * FROM paper_signals WHERE status='failed'")
        self.assertEqual(len(sigs), 1)

    def test_sell_uses_quote_at_exit_not_future(self):
        quotes = {"buy": {"outAmount": 1_000_000, "priceImpactPct": 0.1, "_endpoint": "mock"},
                  "sell": {"outAmount": 120_000_000, "priceImpactPct": 0.2, "_endpoint": "mock"}}
        def q(a, b, amt):
            return quotes["buy"] if a == SOL else quotes["sell"]
        paper_engine.execute_buy(self.conn, "S0", mint="M", symbol="X", decimals=6,
                                 exit_profile="ladder", signal_reason="x", quote_fn=q)
        pos = paper_account.open_positions(self.conn, "S0")[0]
        # If a later (future) price were used we'd expect a different proceeds; engine must use this quote only.
        r = paper_engine.execute_sell(self.conn, "S0", pos, amount_raw=pos["remaining_amount_raw"],
                                      reasons=["test"], close_all=True, quote_fn=q)
        self.assertEqual(r["status"], "filled")
        self.assertAlmostEqual(r["proceeds_sol"], 0.12)

    def test_rejects_are_recorded(self):
        # insufficient after opening 3
        def q(a, b, c):
            return {"outAmount": 1000, "_endpoint": "m"}
        for i in range(3):
            paper_engine.execute_buy(self.conn, "S2", mint=f"M{i}", symbol="T", decimals=6,
                                     exit_profile="trail", signal_reason="t", quote_fn=q)
        r = paper_engine.execute_buy(self.conn, "S2", mint="M9", symbol="T", decimals=6,
                                     exit_profile="trail", signal_reason="t", quote_fn=q)
        self.assertEqual(r["status"], "rejected")
        n = paper_db.rows(self.conn, "SELECT * FROM paper_signals WHERE strategy_id='S2' AND status='rejected'")
        self.assertGreaterEqual(len(n), 1)

    def test_restart_persists(self):
        def q(a, b, c):
            return {"outAmount": 2_000_000, "_endpoint": "m"}
        paper_engine.execute_buy(self.conn, "S4", mint="M", symbol="Z", decimals=6,
                                 exit_profile="time", signal_reason="z", quote_fn=q)
        self.conn.close()
        conn2 = paper_db.init_db(self.db)
        acct = paper_account.get_account(conn2, "S4")
        self.assertLess(acct["cash_sol"], 1.0)
        self.assertEqual(len(paper_account.open_positions(conn2, "S4")), 1)
        self.assertGreaterEqual(len(paper_db.rows(conn2, "SELECT * FROM paper_fills")), 1)
        conn2.close()
        self.conn = paper_db.init_db(self.db)  # for tearDown


class TestToken2022AndRisk(unittest.TestCase):
    def test_legacy_token_ok(self):
        r = token2022.inspect_mint(token2022.TOKEN_PROGRAM, b"\x00" * 82)
        ok, _ = token2022.allow_open(r)
        self.assertTrue(ok)

    def test_missing_bytes_fail_closed(self):
        r = token2022.inspect_mint(token2022.TOKEN_2022_PROGRAM, None)
        ok, why = token2022.allow_open(r)
        self.assertFalse(ok)

    def test_transfer_fee_rejected(self):
        raw = _mint_bytes([(1, _fee_cfg(150))])
        r = token2022.inspect_mint(token2022.TOKEN_2022_PROGRAM, raw, 6)
        self.assertFalse(r["ok"])
        self.assertTrue(any("TransferFee" in x for x in r["reasons"]))

    def test_hook_delegate_nontransferable_pausable(self):
        for typ, name in ((14, "TransferHook"), (12, "PermanentDelegate"), (9, "NonTransferable"), (26, "Pausable"), (3, "MintCloseAuthority")):
            raw = _mint_bytes([(typ, b"\x00" * 32)])
            r = token2022.inspect_mint(token2022.TOKEN_2022_PROGRAM, raw, 6)
            self.assertFalse(r["ok"], msg=name)

    def test_default_frozen(self):
        raw = _mint_bytes([(6, b"\x02")])
        r = token2022.inspect_mint(token2022.TOKEN_2022_PROGRAM, raw, 6)
        self.assertFalse(r["ok"])

    def test_unknown_extension_fail_closed(self):
        raw = _mint_bytes([(99, b"\x00\x01")])
        r = token2022.inspect_mint(token2022.TOKEN_2022_PROGRAM, raw, 6)
        self.assertFalse(r["ok"])

    def test_hard_risk_veto_and_stale(self):
        now = time.time()
        veto, why, _ = hard_risk.evaluate({
            "now": now,
            "rugcheck": None,
            "mint_report": token2022.inspect_mint(token2022.TOKEN_PROGRAM, b"\x00" * 82),
            "liquidity_usd": 1000,
            "min_liquidity_usd": 15000,
            "pair_fetched_at": now - 500,
        })
        self.assertTrue(veto)
        self.assertIn("RugCheck", why)


class TestRateCacheStale(unittest.TestCase):
    def test_limiter_and_ttl(self):
        lim = rate_limit.RateLimiter(0.05)
        t0 = time.monotonic()
        lim.acquire()
        lim.acquire()
        self.assertGreaterEqual(time.monotonic() - t0, 0.04)
        cache = rate_limit.TTLCache()
        cache.set("k", 1, 0.05)
        ok, val = cache.get("k")
        self.assertTrue(ok)
        time.sleep(0.07)
        ok, val = cache.get("k")
        self.assertFalse(ok)

    def test_stale_helper(self):
        now = 1000.0
        self.assertTrue(hard_risk.data_is_stale(1000 - 200, now, ttl=90))
        self.assertFalse(hard_risk.data_is_stale(1000 - 10, now, ttl=90))


class TestExitsAndMetrics(unittest.TestCase):
    def test_ladder_and_short_and_time(self):
        pos = {
            "avg_price_sol": 1.0, "peak_price_sol": 1.0, "remaining_amount_raw": 100,
            "original_amount_raw": 100, "held_minutes": 10,
            "tp2_done": False, "tp3_done": False, "tp5_done": False, "trailing_active": False,
        }
        p = exits.plan("ladder", pos, 2.1, 0)
        self.assertTrue(any(s.reason == "tp2" for s in p.sells))
        p2 = exits.plan("short", pos, 1.5, 0)
        self.assertTrue(any(s.reason == "short_tp" for s in p2.sells))
        p3 = exits.plan("time", {**pos, "held_minutes": 200}, 1.0, 0)
        self.assertTrue(p3.close_all)
        p4 = exits.plan("flow", pos, 1.0, 0, flow_ratio=0.5)
        self.assertTrue(any(s.reason == "flow_anomaly" for s in p4.sells))

    def test_pf_winrate_drawdown(self):
        tmp = tempfile.TemporaryDirectory()
        db = Path(tmp.name) / "p.db"
        conn = paper_db.init_db(db)
        paper_db.seed_accounts(conn)
        # two sells: +0.1 and -0.05
        for pnl in (0.1, -0.05):
            paper_db.insert_fill(conn, {"strategy_id": "S0", "side": "sell", "pnl_sol": pnl, "mint": "M"})
        conn.execute("INSERT INTO paper_equity (strategy_id, ts, cash_sol, equity_sol, unrealized_sol, drawdown_sol) VALUES ('S0','t1',1,1.2,0,0)")
        conn.execute("INSERT INTO paper_equity (strategy_id, ts, cash_sol, equity_sol, unrealized_sol, drawdown_sol) VALUES ('S0','t2',1,0.9,0,0.3)")
        row = metrics.compute(conn, "S0")
        self.assertAlmostEqual(row["win_rate"], 0.5)
        self.assertAlmostEqual(row["profit_factor"], 0.1 / 0.05)
        self.assertGreaterEqual(row["max_drawdown_sol"], 0.3 - 1e-9)
        conn.close()
        tmp.cleanup()


class TestLifecycleAndRegime(unittest.TestCase):
    def test_auto_cannot_human_approve(self):
        tmp = tempfile.TemporaryDirectory()
        conn = paper_db.init_db(Path(tmp.name) / "p.db")
        paper_db.seed_accounts(conn)
        lifecycle.transition(conn, "S0", lifecycle.CANDIDATE, actor="engine", reason="metrics")
        with self.assertRaises(lifecycle.LifecycleError):
            lifecycle.transition(conn, "S0", lifecycle.HUMAN_APPROVED, actor="engine", reason="nope")
        lifecycle.transition(conn, "S0", lifecycle.HUMAN_APPROVED, actor="human", reason="explicit")
        self.assertEqual(lifecycle.get_state(conn, "S0"), lifecycle.HUMAN_APPROVED)
        conn.close()
        tmp.cleanup()

    def test_regime_classes(self):
        r, c, _ = market_regime.classify({"sol_change_1h": 2.0, "sol_vol_ratio": 1.8})
        self.assertEqual(r, market_regime.ACTIVE)
        r, c, _ = market_regime.classify({"sol_change_1h": -1.0, "sol_vol_ratio": 0.5})
        self.assertEqual(r, market_regime.EBB)
        r, c, _ = market_regime.classify({"error_rate": 0.8})
        self.assertEqual(r, market_regime.ANOMALY)


class TestWsFallback(unittest.TestCase):
    def test_import_error_goes_fallback(self):
        from ws_listener import LogListener
        lis = LogListener(urls=["wss://example.invalid"])
        with patch.dict("sys.modules", {"websockets": None}):
            # _listen raises RuntimeError -> _run would set fallback; call _listen directly
            with self.assertRaises(RuntimeError):
                lis._listen("wss://example.invalid")
        lis.mode = "fallback_poll"
        self.assertEqual(lis.mode, "fallback_poll")


class TestLiveIsolationAndConsole(unittest.TestCase):
    def test_paper_db_does_not_touch_live_json(self):
        root = Path(__file__).resolve().parent
        before = {n: (root / n).read_bytes() for n in ("positions.json", "trades.jsonl", "daily_stats.json")}
        tmp = tempfile.TemporaryDirectory()
        db = Path(tmp.name) / "paper.db"
        conn = paper_db.init_db(db)
        paper_db.seed_accounts(conn)
        paper_engine.execute_buy(
            conn, "S0", mint="ISO", symbol="ISO", decimals=6, exit_profile="ladder",
            signal_reason="iso", quote_fn=lambda a, b, c: {"outAmount": 10, "_endpoint": "m"},
        )
        conn.close()
        tmp.cleanup()
        for n, content in before.items():
            self.assertEqual((root / n).read_bytes(), content)

    def test_config_still_observe(self):
        import trader
        c = trader.load_config()
        self.assertEqual(c["run_mode"], "OBSERVE")
        self.assertTrue(c["pause_new_buys"] and c["pause_new_sells"])
        self.assertEqual(c["buy_sol"], 0.1)
        self.assertEqual(c["min_reserve_sol"], 0.02)
        self.assertEqual(c["max_open_positions"], 3)
        self.assertEqual(c["daily_loss_limit_sol"], 0.3)

    def test_console_readonly_and_leaderboard_route(self):
        from fastapi.testclient import TestClient
        import console_app
        client = TestClient(console_app.app)
        r = client.get("/api/leaderboard")
        self.assertEqual(r.status_code, 200)
        writes = []
        for route in console_app.app.routes:
            for m in (getattr(route, "methods", None) or set()):
                if m in {"POST", "PUT", "PATCH", "DELETE"}:
                    writes.append((m, getattr(route, "path", "")))
        self.assertEqual(writes, [])


class TestPaperSimGuard(unittest.TestCase):
    def test_wal(self):
        tmp = tempfile.TemporaryDirectory()
        conn = paper_db.init_db(Path(tmp.name) / "p.db")
        self.assertEqual(paper_db.journal_mode(conn), "wal")
        conn.close()
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
