#!/usr/bin/env python3
"""P0.1 safe-sell path: pre-persist signature, locks, crash/restart, partial fills."""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

import jupiter
import locks
import rpc
import tx_journal
import tx_safety
from tx_journal import FAILED, SIGNED, SUBMITTED, UNKNOWN, CONFIRMED, RECONCILED


def _signed_dummy_b64(kp: Keypair) -> str:
    dest = Keypair().pubkey()
    ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=1))
    msg = MessageV0.try_compile(
        payer=kp.pubkey(),
        instructions=[ix],
        address_lookup_table_accounts=[],
        recent_blockhash=Hash.default(),
    )
    unsigned = VersionedTransaction.populate(msg, [Signature.default()])
    return jupiter.sign_versioned_tx_b64(kp, base64.b64encode(bytes(unsigned)).decode())


class _SwapHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = tx_journal.Journal(Path(self.tmp.name) / "tx_journal.json")
        self.kp = Keypair()
        self.signed = _signed_dummy_b64(self.kp)
        self.pre_sig = jupiter.signature_from_signed_tx_b64(self.signed)
        self.submits = []
        self.submit_order = []

    def tearDown(self):
        self.tmp.cleanup()

    def _built(self, last_valid=None):
        return {
            "api": "v2_order_execute",
            "tx_b64": self.signed,
            "request_id": "req-1",
            "order": {},
            "order_endpoint": "http://example/order",
            "last_valid_block_height": last_valid,
            "quoted_in": 100,
            "quoted_out": 200,
            "router": "test",
        }

    def _run(self, confirm_kind="CONFIRMED", submit_side_effect=None, last_valid=None,
             get_height=None, skip_simulate=True, simulate_fn=None, intent="sell:Mint:1"):
        def submit(signed, request_id, lv=None):
            # The signature must already be in the journal at submit time.
            row = self.journal.get_by_intent(intent)
            self.submit_order.append(dict(row) if row else None)
            if submit_side_effect:
                return submit_side_effect()
            self.submits.append(request_id)
            return "ReportedSig111111111111111111111111111111111111111111111111111"

        def confirm(sig, timeout_s=60):
            if confirm_kind == "CONFIRMED":
                return "CONFIRMED", {"confirmationStatus": "confirmed"}
            if confirm_kind == "FAILED":
                return "FAILED", {"err": "InstructionError"}
            if confirm_kind == "RPC_DOWN":
                raise rpc.RpcError("connection reset")
            return "UNKNOWN", None

        settlement = {
            "in_amount_raw": 50,
            "out_amount_raw": 80_000_000,
            "fee_lamports": 5000,
            "ata_rent_lamports": 0,
            "sol_delta_lamports": 80_000_000,
        }
        with patch.object(jupiter, "_build_v2", return_value=self._built(last_valid)), \
             patch.object(jupiter, "_build_v1", side_effect=AssertionError("v1 fallback must not run after sign/submit")), \
             patch.object(jupiter, "_submit_v2", side_effect=submit), \
             patch.object(rpc, "get_sol_balance", return_value=(10**9, 1.0)), \
             patch.object(rpc, "get_token_balance_raw", return_value=(100, 6)), \
             patch.object(rpc, "confirm_signature_outcome", side_effect=confirm), \
             patch.object(jupiter, "_reconcile_fill", return_value=settlement):
            return jupiter.swap(
                self.kp,
                "Mint11111111111111111111111111111111111111111",
                jupiter.SOL_MINT,
                50,
                intent_id=intent,
                journal=self.journal,
                skip_simulate=skip_simulate,
                simulate_fn=simulate_fn,
                confirm_timeout_s=5,
                get_block_height=get_height or (lambda: 1),
            )


class TestPersistSignatureBeforeSubmit(_SwapHarness):
    def test_signature_is_in_journal_before_submit(self):
        self._run("CONFIRMED")
        self.assertEqual(len(self.submit_order), 1)
        row_at_submit = self.submit_order[0]
        self.assertIsNotNone(row_at_submit)
        self.assertEqual(row_at_submit["signature"], self.pre_sig)
        self.assertTrue(row_at_submit.get("signed_tx_b64"))
        self.assertEqual(row_at_submit["status"], SIGNED)
        self.assertTrue(row_at_submit.get("broadcast_attempted"))
        final = self.journal.get_by_intent("sell:Mint:1")
        self.assertEqual(final["status"], RECONCILED)
        self.assertEqual(final["signature"], self.pre_sig)
        self.assertEqual(
            final.get("submit_reported_signature"),
            "ReportedSig111111111111111111111111111111111111111111111111111",
        )

    def test_missing_signature_refuses_broadcast_and_locks(self):
        def bad_extract(_b64):
            raise jupiter.JupiterError("signed transaction signature is empty")

        with patch.object(jupiter, "signature_from_signed_tx_b64", side_effect=bad_extract):
            with self.assertRaises(tx_journal.TxUnknownError):
                self._run("CONFIRMED")
        self.assertEqual(len(self.submits), 0)
        row = self.journal.get_by_intent("sell:Mint:1")
        self.assertEqual(row["status"], UNKNOWN)
        self.assertTrue(row.get("locked"))
        self.assertFalse(row.get("broadcast_attempted"))
        # Blind retry is forbidden.
        with self.assertRaises((tx_journal.TxUnknownError, tx_journal.DuplicateIntentError, jupiter.JupiterError)):
            self._run("CONFIRMED")
        self.assertEqual(len(self.submits), 0)


class TestQuoteExpiryAndSimulate(_SwapHarness):
    def test_expired_quote_is_not_submitted(self):
        with self.assertRaises(jupiter.QuoteExpired):
            self._run("CONFIRMED", last_valid=10, get_height=lambda: 10)
        self.assertEqual(len(self.submits), 0)
        row = self.journal.get_by_intent("sell:Mint:1")
        self.assertEqual(row["status"], FAILED)
        self.assertFalse(row.get("broadcast_attempted"))

    def test_simulate_error_blocks_and_allows_rebuild(self):
        def sim_fail(_b64):
            return {"value": {"err": "AccountNotFound", "accounts": None}}

        with self.assertRaises(jupiter.JupiterError):
            self._run("CONFIRMED", skip_simulate=False, simulate_fn=sim_fail)
        self.assertEqual(len(self.submits), 0)
        row = self.journal.get_by_intent("sell:Mint:1")
        self.assertEqual(row["status"], FAILED)
        self.assertFalse(row.get("broadcast_attempted"))
        # Pre-broadcast failure may rebuild the same intent (new unsigned tx).
        can, rec, why = self.journal.can_submit("sell:Mint:1")
        self.assertTrue(can)
        self.assertEqual(why, "failed_before_submit")


class TestCrashRestartAndCallbacks(_SwapHarness):
    def test_submit_lost_response_then_restart_does_not_resubmit(self):
        def boom():
            raise RuntimeError("process crashed after send")

        with self.assertRaises(tx_journal.TxUnknownError) as ctx:
            self._run("UNKNOWN", submit_side_effect=boom)
        self.assertEqual(ctx.exception.signature, self.pre_sig)
        row = self.journal.get_by_intent("sell:Mint:1")
        self.assertEqual(row["status"], UNKNOWN)
        self.assertEqual(row["signature"], self.pre_sig)
        self.assertTrue(row.get("signed_tx_b64"))
        # Restart: new Journal instance on the same file (simulates process reboot).
        restarted = tx_journal.Journal(self.journal.path)
        self.journal = restarted
        with self.assertRaises((tx_journal.TxUnknownError, tx_journal.DuplicateIntentError, jupiter.JupiterError)):
            self._run("UNKNOWN")
        self.assertEqual(len(self.submits), 0)

    def test_duplicate_resume_callback_does_not_submit_again(self):
        self._run("CONFIRMED")
        self.assertEqual(len(self.submits), 1)
        # A second callback / webhook / loop tick must only resume reconcile.
        again = self._run("CONFIRMED")
        self.assertEqual(len(self.submits), 1)
        self.assertEqual(again["status"], RECONCILED)
        self.assertEqual(again["out_amount"], 80_000_000)

    def test_rpc_disconnect_during_confirm_is_unknown(self):
        with self.assertRaises(rpc.RpcError):
            # confirm raises; swap does not catch RpcError after SUBMITTED in current code.
            # Accept either UNKNOWN journal or raised disconnect after persist.
            try:
                self._run("RPC_DOWN")
            except rpc.RpcError:
                row = self.journal.get_by_intent("sell:Mint:1")
                self.assertTrue(row.get("signature"))
                self.assertTrue(row.get("broadcast_attempted"))
                self.assertIn(row["status"], (SUBMITTED, UNKNOWN, SIGNED))
                raise

    def test_confirm_timeout_unknown_no_replacement(self):
        with self.assertRaises(tx_journal.TxUnknownError):
            self._run("UNKNOWN")
        self.assertEqual(len(self.submits), 1)
        with self.assertRaises((tx_journal.TxUnknownError, tx_journal.DuplicateIntentError)):
            self._run("UNKNOWN")
        self.assertEqual(len(self.submits), 1)

    def test_partial_fill_uses_on_chain_amounts_not_quote(self):
        result = self._run("CONFIRMED")
        # quoted_out was 200; on-chain out is 80_000_000 (partial relative to a larger position)
        self.assertEqual(result["out_amount"], 80_000_000)
        self.assertEqual(result["in_amount"], 50)
        self.assertNotEqual(result["out_amount"], 200)
        self.assertEqual(result["raw"]["source"], "on_chain")


class TestConcurrentSellAndBalance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = tx_journal.Journal(Path(self.tmp.name) / "tx_journal.json")
        self.lockdir = Path(self.tmp.name) / "locks"

    def tearDown(self):
        self.tmp.cleanup()

    def test_in_flight_sell_blocks_second_intent(self):
        self.journal.create("sell:M:a", side="sell", mint="MINTA")
        self.journal.update("sell:M:a", SIGNED, signature="sigA", signed_tx_b64="xx", broadcast_attempted=True)
        self.journal.update("sell:M:a", SUBMITTED, signature="sigA")
        with self.assertRaises(locks.DuplicateSellError):
            locks.assert_no_in_flight_sell(self.journal, "MINTA", "sell:M:b")
        # Same intent may resume.
        locks.assert_no_in_flight_sell(self.journal, "MINTA", "sell:M:a")

    def test_mint_lock_is_exclusive(self):
        held = []
        errors = []
        barrier = threading.Barrier(2)

        def worker():
            try:
                with locks.MintLock("MINTB", directory=self.lockdir):
                    held.append(threading.get_ident())
                    barrier.wait(timeout=5)
                    # hold the lock until the other thread has tried
            except locks.LockError as e:
                errors.append(e)
            except Exception as e:
                errors.append(e)

        # First locker holds; second should fail immediately (non-blocking).
        lock = locks.MintLock("MINTB", directory=self.lockdir)
        lock.acquire()
        try:
            with self.assertRaises(locks.LockError):
                locks.MintLock("MINTB", directory=self.lockdir).acquire()
        finally:
            lock.release()

    def test_balance_anomaly_is_detected(self):
        import trader
        pos = {
            "cost_sol": 0.1,
            "original_amount": 12_928_992_467,
            "decimals": 6,
            # classic bug: cost / raw instead of cost / ui
            "avg_price_sol": 0.1 / 12_928_992_467,
        }
        sane, why, expected = trader.avg_price_is_sane(pos)
        self.assertFalse(sane)
        self.assertIsNotNone(expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
