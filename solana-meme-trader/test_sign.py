#!/usr/bin/env python3
"""Signing must use versioned message bytes, not raw bytes(msg)."""
from __future__ import annotations

import base64
import unittest

from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0, to_bytes_versioned
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

import jupiter


class TestSignVersionedTx(unittest.TestCase):
    def test_versioned_signature_verifies(self):
        kp = Keypair()
        dest = Keypair().pubkey()
        ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=1))
        msg = MessageV0.try_compile(
            payer=kp.pubkey(),
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=Hash.default(),
        )
        unsigned = VersionedTransaction.populate(msg, [Signature.default()])
        signed_b64 = jupiter.sign_versioned_tx_b64(
            kp, base64.b64encode(bytes(unsigned)).decode()
        )
        signed = VersionedTransaction.from_bytes(base64.b64decode(signed_b64))
        signed.verify_and_hash_message()
        results = list(signed.verify_with_results())
        self.assertEqual(results, [True])
        self.assertTrue(list(signed.signatures)[0].verify(kp.pubkey(), bytes(to_bytes_versioned(msg))))

    def test_raw_bytes_msg_signature_does_not_verify(self):
        kp = Keypair()
        dest = Keypair().pubkey()
        ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=1))
        msg = MessageV0.try_compile(
            payer=kp.pubkey(),
            instructions=[ix],
            address_lookup_table_accounts=[],
            recent_blockhash=Hash.default(),
        )
        bad = kp.sign_message(bytes(msg))
        self.assertFalse(bad.verify(kp.pubkey(), bytes(to_bytes_versioned(msg))))


if __name__ == "__main__":
    unittest.main()
