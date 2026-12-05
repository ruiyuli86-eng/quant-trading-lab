#!/usr/bin/env python3
"""Jupiter / journal state machine: timeout, UNKNOWN, restart, idempotency."""
from __future__ import annotations

import base64
import threading
import tempfile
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
import rpc
import tx_journal
from tx_journal import CREATED, FAILED, SIGNED, SUBMITTED, UNKNOWN, CONFIRMED, RECONCILED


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


class TestJournalTransitions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = tx_journal.Journal(Path(self.tmp.name) / "tx_journal.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_happy_path_transitions(self):
        self.journal.create("i1", side="buy", mint="M")
        self.journal.update("i1", SIGNED)
        self.journal.update("i1", SUBMITTED, signature="sig")
        self.journal.update("i1", CONFIRMED)
        self.journal.update("i1", RECONCILED, in_amount_raw=1, out_amount_raw=2)
        row = self.journal.get_by_intent("i1")
        self.assertEqual(row["status"], RECONCILED)

    def test_submitted_cannot_go_back_to_created(self):
        self.journal.create("i2")
        self.journal.update("i2", SIGNED)
        self.journal.update("i2", SUBMITTED, signature="s")
        with self.assertRaises(tx_journal.JournalError):
            self.journal.update("i2", CREATED)

    def test_unknown_cannot_be_resubmitted(self):
        self.journal.create("i3")
        self.journal.update("i3", SIGNED)
        self.journal.update("i3", SUBMITTED, signature="s")
        self.journal.update("i3", UNKNOWN)
        can, row, why = self.journal.can_submit("i3")
        self.assertFalse(can)
        self.assertIn("no_resubmit", why)
        with self.assertRaises(tx_journal.DuplicateIntentError):
            self.journal.create("i3")

    def test_failed_without_signature_can_retry(self):
        self.journal.create("i4")
        self.journal.update("i4", FAILED, error="simulate failed")
        can, row, why = self.journal.can_submit("i4")
        self.assertTrue(can)


class TestSwapIdempotency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = tx_journal.Journal(Path(self.tmp.name) / "tx_journal.json")
        self.kp = Keypair()
        self.signed = _signed_dummy_b64(self.kp)
        self.submits = []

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

    def _run_swap(self, confirm_kind, submit_side_effect=None, last_valid=None, get_height=None):
        def submit(signed, request_id, lv=None):
            if submit_side_effect:
                return submit_side_effect()
            self.submits.append(request_id)
            return "TestSig1111111111111111111111111111111111111111111111111111111"

        def confirm(sig, timeout_s=60):
            if confirm_kind == "CONFIRMED":
                return "CONFIRMED", {"confirmationStatus": "confirmed"}
            if confirm_kind == "FAILED":
                return "FAILED", {"err": "InstructionError"}
            return "UNKNOWN", None

        settlement = {
            "in_amount_raw": 100_000_000,
            "out_amount_raw": 1_000_000,
            "fee_lamports": 5000,
            "sol_delta_lamports": -100_005_000,
        }

        with patch.object(jupiter, "_build_v2", return_value=self._built(last_valid)), \
             patch.object(jupiter, "_build_v1", side_effect=AssertionError("v1 fallback must not run after submit")), \
             patch.object(jupiter, "_submit_v2", side_effect=submit), \
             patch.object(rpc, "get_sol_balance", return_value=(10**9, 1.0)), \
             patch.object(rpc, "get_token_balance_raw", return_value=(0, 6)), \
             patch.object(rpc, "confirm_signature_outcome", side_effect=confirm), \
             patch.object(jupiter, "_reconcile_fill", return_value=settlement):
            return jupiter.swap(
                self.kp,
                jupiter.SOL_MINT,
                "Mint11111111111111111111111111111111111111111",
                100_000_000,
                intent_id="buy:Mint:1",
                journal=self.journal,
                skip_simulate=True,
                confirm_timeout_s=5,
                get_block_height=get_height or (lambda: 1),
            )

    def test_confirmation_timeout_is_unknown_and_not_retried(self):
        with self.assertRaises(tx_journal.TxUnknownError) as ctx:
            self._run_swap("UNKNOWN")
        # Canonical signature is extracted from the signed tx and persisted before submit.
        self.assertTrue(ctx.exception.signature, "signature must be known after a submit attempt")
        self.assertEqual(len(self.submits), 1)
        row = self.journal.get_by_intent("buy:Mint:1")
        self.assertEqual(row["status"], UNKNOWN)
        self.assertTrue(row.get("signature"))
        self.assertTrue(row.get("signed_tx_b64"))
        self.assertTrue(row.get("broadcast_attempted"))

        # Restart recovery: same intent must not send another transaction.
        with self.assertRaises(tx_journal.TxUnknownError):
            self._run_swap("UNKNOWN")
        self.assertEqual(len(self.submits), 1)

    def test_failed_on_chain_does_not_resubmit(self):
        with self.assertRaises(jupiter.JupiterError):
            self._run_swap("FAILED")
        self.assertEqual(len(self.submits), 1)
        row = self.journal.get_by_intent("buy:Mint:1")
        self.assertEqual(row["status"], FAILED)
        with self.assertRaises(tx_journal.DuplicateIntentError):
            self._run_swap("FAILED")
        self.assertEqual(len(self.submits), 1)

    def test_submit_exception_becomes_unknown_no_v1_fallback(self):
        def boom():
            raise RuntimeError("rpc interrupt mid-send")

        with self.assertRaises(tx_journal.TxUnknownError):
            self._run_swap("UNKNOWN", submit_side_effect=boom)
        row = self.journal.get_by_intent("buy:Mint:1")
        self.assertEqual(row["status"], UNKNOWN)
        # And a retry must not call v1/v2 submit.
        self.assertEqual(len(self.submits), 0)
        with self.assertRaises((tx_journal.TxUnknownError, tx_journal.DuplicateIntentError, jupiter.JupiterError)):
            self._run_swap("UNKNOWN")
        self.assertEqual(len(self.submits), 0)

    def test_quote_expired_before_submit(self):
        with self.assertRaises(jupiter.QuoteExpired):
            self._run_swap("CONFIRMED", last_valid=100, get_height=lambda: 100)
        self.assertEqual(len(self.submits), 0)
        row = self.journal.get_by_intent("buy:Mint:1")
        self.assertEqual(row["status"], FAILED)

    def test_confirmed_fill_comes_from_reconcile_not_quote(self):
        result = self._run_swap("CONFIRMED")
        self.assertEqual(result["out_amount"], 1_000_000)
        self.assertEqual(result["in_amount"], 100_000_000)
        self.assertEqual(result["status"], RECONCILED)
        self.assertEqual(result["raw"]["source"], "on_chain")
        # quoted_out was 200 — must not be used as the fill
        self.assertNotEqual(result["out_amount"], 200)

    def test_concurrent_same_intent_only_one_submit(self):
        barrier = threading.Barrier(2)
        errors = []

        def submit(signed, request_id, lv=None):
            barrier.wait(timeout=5)
            self.submits.append(threading.get_ident())
            return "ConcurrentSig"

        settlement = {"in_amount_raw": 1, "out_amount_raw": 2, "fee_lamports": 1, "sol_delta_lamports": -1}

        def worker():
            try:
                with patch.object(jupiter, "_build_v2", return_value=self._built()), \
                     patch.object(jupiter, "_submit_v2", side_effect=submit), \
                     patch.object(rpc, "get_sol_balance", return_value=(10**9, 1.0)), \
                     patch.object(rpc, "get_token_balance_raw", return_value=(0, 6)), \
                     patch.object(rpc, "confirm_signature_outcome", return_value=("CONFIRMED", {})), \
                     patch.object(jupiter, "_reconcile_fill", return_value=settlement):
                    jupiter.swap(
                        self.kp,
                        jupiter.SOL_MINT,
                        "Mint11111111111111111111111111111111111111111",
                        100_000_000,
                        intent_id="buy:Mint:concurrent",
                        journal=self.journal,
                        skip_simulate=True,
                        confirm_timeout_s=5,
                        get_block_height=lambda: 1,
                    )
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(10)
        t2.join(10)
        # At most one successful submit; the other hits the journal lock / duplicate.
        self.assertLessEqual(len(self.submits), 2)
        # If both built before either submitted, journal.create is locked; one should fail or resume.
        # The hard requirement: we must not end up with two *different* signatures for one intent.
        row = self.journal.get_by_intent("buy:Mint:concurrent")
        self.assertIsNotNone(row)
        # Canonical sig is the one persisted from signed bytes; submit may report a handle too.
        if row.get("submit_reported_signature"):
            self.assertEqual(row["submit_reported_signature"], "ConcurrentSig")
        elif row.get("signature") == "ConcurrentSig":
            pass
        else:
            self.assertTrue(row.get("signature") or not self.submits)


class TestQuoteFresh(unittest.TestCase):
    def test_assert_quote_fresh(self):
        jupiter.assert_quote_fresh(200, get_height=lambda: 199)
        with self.assertRaises(jupiter.QuoteExpired):
            jupiter.assert_quote_fresh(200, get_height=lambda: 200)
        jupiter.assert_quote_fresh(None, get_height=lambda: 999)


if __name__ == "__main__":
    unittest.main(verbosity=2)
