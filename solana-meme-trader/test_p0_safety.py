#!/usr/bin/env python3
"""P0 safety: RugCheck fail-closed, quote units, corrupt files, dry-run isolation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import risk
import scanner
import trader
from amounts import avg_price_sol

SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


class TestRugcheckFailClosed(unittest.TestCase):
    def test_timeout_or_transport_error_blocks(self):
        with patch.object(scanner, "http_get_json", side_effect=TimeoutError("timed out")):
            ok, msg = scanner.rugcheck_ok("Mint")
        self.assertFalse(ok)
        self.assertIn("拒绝开仓", msg)

    def test_non_object_response_blocks(self):
        with patch.object(scanner, "http_get_json", return_value=["not", "a", "dict"]):
            ok, msg = scanner.rugcheck_ok("Mint")
        self.assertFalse(ok)
        self.assertIn("格式异常", msg)

    def test_missing_authority_fields_blocks(self):
        with patch.object(scanner, "http_get_json", return_value={"topHolders": []}):
            ok, msg = scanner.rugcheck_ok("Mint")
        self.assertFalse(ok)
        self.assertIn("缺少", msg)

    def test_malformed_top_holders_blocks(self):
        payload = {"mintAuthority": None, "freezeAuthority": None, "topHolders": "oops"}
        with patch.object(scanner, "http_get_json", return_value=payload):
            ok, msg = scanner.rugcheck_ok("Mint")
        self.assertFalse(ok)

    def test_clean_report_passes(self):
        payload = {
            "mintAuthority": None,
            "freezeAuthority": None,
            "topHolders": [{"pct": 5}, {"pct": 4}],
            "markets": [{"lpLockedPct": 0}],
            "risks": [],
        }
        with patch.object(scanner, "http_get_json", return_value=payload):
            ok, msg = scanner.rugcheck_ok("Mint", dex_id="pumpswap")
        self.assertTrue(ok)
        self.assertIn("RugCheck", msg)


class TestQuoteTokenUnits(unittest.TestCase):
    def test_sol_quote_uses_price_native(self):
        pair = {
            "quoteToken": {"address": SOL},
            "priceNative": "0.00001",
            "priceUsd": "0.001",
        }
        price, src = scanner.price_sol_from_pair(pair, sol_usd=100.0)
        self.assertEqual(price, 0.00001)
        self.assertEqual(src, "sol_native")

    def test_usdc_quote_is_not_treated_as_sol(self):
        # priceNative here is in USDC, not SOL. Using it as SOL would inflate multiples.
        pair = {
            "quoteToken": {"address": USDC},
            "priceNative": "0.004841",
            "priceUsd": "0.004841",
        }
        rejected, src = scanner.price_sol_from_pair(pair, sol_usd=0.0)
        self.assertEqual(rejected, 0.0)
        self.assertIn("non_sol", src)
        converted, src2 = scanner.price_sol_from_pair(pair, sol_usd=100.0)
        self.assertAlmostEqual(converted, 0.004841 / 100.0)
        self.assertEqual(src2, "usd_converted")

    def test_usdc_native_would_falsely_trigger_tp_if_misused(self):
        # Demonstrate the danger, then show the helper prevents it.
        avg = 7.021053198828312e-05  # mihao correct SOL avg
        usdc_native = 0.004841
        false_multiple = usdc_native / avg
        self.assertGreater(false_multiple, 5)
        plan = risk.plan_exits(avg, avg, usdc_native, 1000, 1000, False, False, False, False)
        self.assertTrue(plan.tp2_done)
        # Correct conversion does not trigger.
        price, _ = scanner.price_sol_from_pair(
            {"quoteToken": {"address": USDC}, "priceNative": usdc_native, "priceUsd": usdc_native},
            sol_usd=70.0,
        )
        plan2 = risk.plan_exits(avg, avg, price, 1000, 1000, False, False, False, False)
        self.assertEqual(plan2.sells, [])
        self.assertLess(plan2.multiple, 2)


class TestCorruptPositions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patcher = patch.object(trader, "ROOT", self.root)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_missing_file_is_empty_book(self):
        data = trader.load_positions(dry_run=False)
        self.assertEqual(data["open"], {})

    def test_invalid_json_is_hard_error(self):
        path = self.root / "positions.json"
        path.write_text("{not json")
        with self.assertRaises(trader.PositionsError):
            trader.load_positions(dry_run=False)

    def test_missing_open_key_is_hard_error(self):
        (self.root / "positions.json").write_text(json.dumps({"positions": {}}))
        with self.assertRaises(trader.PositionsError):
            trader.load_positions(dry_run=False)

    def test_missing_required_fields_is_hard_error(self):
        payload = {"open": {"Mint": {"symbol": "X"}}, "closed": []}
        (self.root / "positions.json").write_text(json.dumps(payload))
        with self.assertRaises(trader.PositionsError) as ctx:
            trader.load_positions(dry_run=False)
        self.assertIn("缺少必要字段", str(ctx.exception))

    def test_scan_and_buy_refuses_when_positions_corrupt(self):
        (self.root / "positions.json").write_text("[]")
        with patch.object(trader, "load_config", return_value={
            "pause_new_buys": False,
            "buy_sol": 0.1,
            "min_reserve_sol": 0.02,
            "max_open_positions": 3,
            "daily_loss_limit_sol": 0.3,
            "min_score": 65,
        }), patch.object(trader, "_buys_paused", return_value=False):
            # public_key / rpc should not even be needed; corrupt file fails first
            result = trader.scan_and_buy(dry_run=False)
        self.assertEqual(result, [])


class TestDryRunIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patcher = patch.object(trader, "ROOT", self.root)
        self.patcher.start()
        live_pos = {
            "open": {
                "Mint111": {
                    "symbol": "TEST",
                    "mint": "Mint111",
                    "original_amount": 1_000_000,
                    "remaining_amount": 1_000_000,
                    "cost_sol": 0.1,
                    "avg_price_sol": 0.1,
                    "decimals": 6,
                    "tp2_done": False,
                    "tp3_done": False,
                    "tp5_done": False,
                    "trailing_active": False,
                }
            },
            "closed": [],
        }
        (self.root / "positions.json").write_text(json.dumps(live_pos, indent=2))
        (self.root / "trades.jsonl").write_text('{"side":"buy","mint":"Mint111"}\n')
        (self.root / "daily_stats.json").write_text(json.dumps({
            "date": "2000-01-01",
            "realized_pnl_sol": -0.001,
            "buys": 1,
            "sells": 1,
            "circuit_breaker": False,
        }))
        (self.root / "alerted.json").write_text("{}")
        # load_daily reads config from ROOT
        (self.root / "config.json").write_text((Path(__file__).resolve().parent / "config.json").read_text())
        self.live_snapshot = {
            "positions": (self.root / "positions.json").read_text(),
            "trades": (self.root / "trades.jsonl").read_text(),
            "daily": (self.root / "daily_stats.json").read_text(),
            "alerted": (self.root / "alerted.json").read_text(),
        }

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def _assert_live_untouched(self):
        for name, content in self.live_snapshot.items():
            path = {
                "positions": self.root / "positions.json",
                "trades": self.root / "trades.jsonl",
                "daily": self.root / "daily_stats.json",
                "alerted": self.root / "alerted.json",
            }[name]
            self.assertEqual(path.read_text(), content, f"live {name} was modified by dry-run")

    def test_append_trade_dry_run_writes_sidecar_only(self):
        trader.append_trade({"side": "buy", "mint": "X"}, dry_run=True)
        self.assertTrue((self.root / "dry_run" / "trades.jsonl").exists())
        self._assert_live_untouched()

    def test_save_positions_and_daily_dry_run(self):
        data = trader.load_positions(dry_run=True)
        data["open"]["Mint111"]["remaining_amount"] = 1
        trader.save_positions(data, dry_run=True)
        daily = trader.load_daily(dry_run=True)
        daily["realized_pnl_sol"] = -9.9
        trader.save_daily(daily, dry_run=True)
        self._assert_live_untouched()
        self.assertTrue((self.root / "dry_run" / "positions.json").exists())
        self.assertTrue((self.root / "dry_run" / "daily_stats.json").exists())
        dry_pos = json.loads((self.root / "dry_run" / "positions.json").read_text())
        self.assertEqual(dry_pos["open"]["Mint111"]["remaining_amount"], 1)


class TestBalanceAndAvgSanity(unittest.TestCase):
    def test_avg_price_is_sane_detects_millionx_bug(self):
        pos = {
            "cost_sol": 0.1,
            "original_amount": 12_928_992_467,
            "decimals": 6,
            "avg_price_sol": 7.734554742393138e-12,  # raw-as-ui
        }
        ok, why, expected = trader.avg_price_is_sane(pos)
        self.assertFalse(ok)
        self.assertIsNotNone(expected)
        self.assertAlmostEqual(float(expected), 7.734554742393138e-06, places=12)

    def test_avg_price_is_sane_accepts_corrected(self):
        pos = {
            "cost_sol": 0.1,
            "original_amount": 12_928_992_467,
            "decimals": 6,
            "avg_price_sol": float(avg_price_sol(0.1, 12_928_992_467, 6)),
        }
        ok, why, expected = trader.avg_price_is_sane(pos)
        self.assertTrue(ok, why)

    def test_parse_swap_settlement_buy(self):
        owner = "Owner111111111111111111111111111111111111111"
        mint = "Token11111111111111111111111111111111111111"
        tx = {
            "slot": 1,
            "blockTime": 1,
            "transaction": {"message": {"accountKeys": [owner, "Other"]}},
            "meta": {
                "err": None,
                "fee": 5000,
                "preBalances": [200_000_000, 0],
                "postBalances": [99_995_000, 0],
                "preTokenBalances": [],
                "postTokenBalances": [
                    {
                        "owner": owner,
                        "mint": mint,
                        "uiTokenAmount": {"amount": "1234567", "decimals": 6},
                    }
                ],
            },
        }
        s = __import__("rpc").parse_swap_settlement(tx, owner, SOL, mint)
        self.assertEqual(s["fee_lamports"], 5000)
        self.assertEqual(s["out_amount_raw"], 1_234_567)
        # pre 200e6 - post 99_995_000 - fee 5000 = 100_000_000 spent on swap
        self.assertEqual(s["in_amount_raw"], 100_000_000)
        self.assertEqual(s["sol_delta_lamports"], 99_995_000 - 200_000_000)

    def test_parse_swap_settlement_excludes_ata_rent_from_cost(self):
        owner = "Owner111111111111111111111111111111111111111"
        mint = "Token11111111111111111111111111111111111111"
        # wallet spends 0.1 SOL + 6058 fee + 1_513_840 ATA rent
        pre_sol, fee, rent, swap = 500_000_000, 6058, 1_513_840, 100_000_000
        post_sol = pre_sol - swap - fee - rent
        tx = {
            "slot": 1,
            "blockTime": 1,
            "transaction": {"message": {"accountKeys": [owner, "Other", "ATA"]}},
            "meta": {
                "err": None,
                "fee": fee,
                "preBalances": [pre_sol, 0, 0],
                "postBalances": [post_sol, 0, rent],
                "preTokenBalances": [],
                "postTokenBalances": [
                    {
                        "accountIndex": 2,
                        "owner": owner,
                        "mint": mint,
                        "uiTokenAmount": {"amount": "12928992467", "decimals": 6},
                    }
                ],
            },
        }
        s = __import__("rpc").parse_swap_settlement(tx, owner, SOL, mint)
        self.assertEqual(s["ata_rent_lamports"], rent)
        self.assertEqual(s["in_amount_raw"], swap)
        self.assertEqual(s["out_amount_raw"], 12_928_992_467)

    def test_parse_swap_settlement_rejects_failed_tx(self):
        tx = {"meta": {"err": {"InstructionError": [0, "Custom"]}}, "transaction": {"message": {"accountKeys": []}}}
        with self.assertRaises(Exception):
            __import__("rpc").parse_swap_settlement(tx, "O", SOL, "M")


class TestPauseAndLimits(unittest.TestCase):
    def test_config_funds_and_pauses(self):
        cfg = trader.load_config()
        self.assertEqual(cfg["buy_sol"], 0.1)
        self.assertEqual(cfg["max_open_positions"], 3)
        self.assertEqual(cfg["daily_loss_limit_sol"], 0.3)
        self.assertTrue(cfg["pause_new_buys"])
        self.assertTrue(cfg["pause_new_sells"])

    def test_scan_and_buy_respects_pause_on_live(self):
        with patch.object(trader, "load_config", return_value={
            "pause_new_buys": True,
            "buy_sol": 0.1,
            "min_reserve_sol": 0.02,
            "max_open_positions": 3,
            "daily_loss_limit_sol": 0.3,
        }), patch.object(trader, "public_key_str", side_effect=AssertionError("must not load wallet when paused")):
            result = trader.scan_and_buy(dry_run=False)
        self.assertEqual(result, [])


class TestSimulateGate(unittest.TestCase):
    def test_simulate_error_blocks(self):
        from solders.hash import Hash
        from solders.keypair import Keypair
        from solders.message import MessageV0
        from solders.signature import Signature
        from solders.system_program import TransferParams, transfer
        from solders.transaction import VersionedTransaction
        import base64
        import tx_safety

        kp = Keypair()
        dest = Keypair().pubkey()
        ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=1))
        msg = MessageV0.try_compile(
            payer=kp.pubkey(),
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=Hash.default(),
        )
        tx = VersionedTransaction.populate(msg, [Signature.default()])
        signed = jupiter.sign_versioned_tx_b64.__wrapped__ if False else None
        # just sign via jupiter helper
        import jupiter as jup

        signed_b64 = jup.sign_versioned_tx_b64(kp, base64.b64encode(bytes(tx)).decode())

        def sim_fail(_b64):
            return {"value": {"err": "AccountNotFound", "accounts": None}}

        with self.assertRaises(tx_safety.TxSafetyError) as ctx:
            tx_safety.validate_and_simulate(
                signed_b64,
                wallet=str(kp.pubkey()),
                max_sol_outflow_lamports=1_000_000,
                pre_sol_lamports=10**9,
                simulate_fn=sim_fail,
            )
        self.assertIn("simulateTransaction", str(ctx.exception))

    def test_simulate_success_and_outflow_cap(self):
        from solders.hash import Hash
        from solders.keypair import Keypair
        from solders.message import MessageV0
        from solders.signature import Signature
        from solders.system_program import TransferParams, transfer
        from solders.transaction import VersionedTransaction
        import base64
        import jupiter as jup
        import tx_safety

        kp = Keypair()
        dest = Keypair().pubkey()
        ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=1))
        msg = MessageV0.try_compile(
            payer=kp.pubkey(),
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=Hash.default(),
        )
        tx = VersionedTransaction.populate(msg, [Signature.default()])
        signed_b64 = jup.sign_versioned_tx_b64(kp, base64.b64encode(bytes(tx)).decode())
        pre = 1_000_000_000

        def sim_ok(_b64):
            return {"value": {"err": None, "accounts": [{"lamports": pre - 50_000}]}}

        info = tx_safety.validate_and_simulate(
            signed_b64,
            wallet=str(kp.pubkey()),
            max_sol_outflow_lamports=100_000,
            pre_sol_lamports=pre,
            simulate_fn=sim_ok,
        )
        self.assertEqual(info["simulated_outflow_lamports"], 50_000)

        def sim_drain(_b64):
            return {"value": {"err": None, "accounts": [{"lamports": pre - 5_000_000}]}}

        with self.assertRaises(tx_safety.TxSafetyError):
            tx_safety.validate_and_simulate(
                signed_b64,
                wallet=str(kp.pubkey()),
                max_sol_outflow_lamports=100_000,
                pre_sol_lamports=pre,
                simulate_fn=sim_drain,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
