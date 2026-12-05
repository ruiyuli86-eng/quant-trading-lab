"""Targeted tests: one wallet, one live manager. No network, no real wallet file."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import wallet_lease

WALLET = "WaLLetDemoPubkey1111111111111111111111111111"


class TestWalletLease(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="lease-test-"))
        self.a = self.tmp / "old"
        self.b = self.tmp / "new"
        self.a.mkdir()
        self.b.mkdir()

    def _copy_lease(self, src: Path, dst: Path) -> None:
        (dst / "ops").mkdir(parents=True, exist_ok=True)
        (dst / "ops" / "wallet_lease.json").write_text(
            (src / "ops" / "wallet_lease.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    def test_second_machine_refuses_without_takeover(self) -> None:
        lease, how = wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        self.assertEqual(lease["status"], "held")
        self.assertTrue(how)
        self._copy_lease(self.a, self.b)
        wallet_lease.get_instance_id(self.b, create=True)
        with self.assertRaises(wallet_lease.ForeignLeaseError):
            wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.b)
        ok, why = wallet_lease.assert_may_trade("sell", WALLET, self.b, check_chain=False)
        self.assertFalse(ok)
        self.assertIn("foreign", why)

    def test_release_then_new_machine_acquires(self) -> None:
        wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        wallet_lease.release_lease(self.a)
        self.assertEqual(wallet_lease.load_lease(self.a)["status"], "released")
        self._copy_lease(self.a, self.b)
        lease, how = wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.b)
        self.assertEqual(lease["status"], "held")
        self.assertEqual(lease["instance_id"], wallet_lease.get_instance_id(self.b))
        ok, why = wallet_lease.assert_may_trade("buy", WALLET, self.b, check_chain=False)
        self.assertTrue(ok, why)

    def test_takeover_allows_acquire_and_blocks_old_machine(self) -> None:
        wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        old_id = wallet_lease.get_instance_id(self.a)
        self._copy_lease(self.a, self.b)
        (self.b / "WALLET_TAKEOVER").write_text(
            json.dumps(
                {
                    "wallet": WALLET,
                    "old_instance_id": old_id,
                    "confirm": "OLD_MACHINE_STOPPED",
                }
            ),
            encoding="utf-8",
        )
        lease, how = wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.b)
        self.assertEqual(lease["status"], "held")
        ok, why = wallet_lease.assert_may_trade("sell", WALLET, self.b, check_chain=False)
        self.assertTrue(ok, why)
        # old host now sees the new lease (shared-copy / operator mistake)
        self._copy_lease(self.b, self.a)
        ok, why = wallet_lease.assert_may_trade("sell", WALLET, self.a, check_chain=False)
        self.assertFalse(ok)
        self.assertIn("foreign", why)

    def test_wrong_takeover_is_rejected(self) -> None:
        wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        self._copy_lease(self.a, self.b)
        (self.b / "WALLET_TAKEOVER").write_text(
            json.dumps(
                {
                    "wallet": WALLET,
                    "old_instance_id": "not-the-old-id",
                    "confirm": "OLD_MACHINE_STOPPED",
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(wallet_lease.ForeignLeaseError):
            wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.b)

    def test_unknown_chain_signature_blocks_trade(self) -> None:
        wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        (self.a / "ops" / "known_signatures.json").write_text(
            json.dumps({"signatures": ["knownsig"]}), encoding="utf-8"
        )
        orig = wallet_lease.fetch_recent_signatures
        wallet_lease.fetch_recent_signatures = lambda owner, limit=30: ["knownsig", "foreignsig"]
        try:
            ok, why = wallet_lease.assert_may_trade("sell", WALLET, self.a, check_chain=True)
            self.assertFalse(ok)
            self.assertIn("unknown", why)
        finally:
            wallet_lease.fetch_recent_signatures = orig

    def test_same_machine_renews(self) -> None:
        first, _ = wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        second, how = wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        self.assertEqual(how, "renewed")
        self.assertEqual(first["instance_id"], second["instance_id"])
        ok, why = wallet_lease.assert_may_trade("sell", WALLET, self.a, check_chain=False)
        self.assertTrue(ok, why)

    def test_packaged_snapshot_is_foreign_on_new_host(self) -> None:
        wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.a)
        snap = wallet_lease.snapshot_for_pack(self.a, wallet=WALLET)
        self.assertTrue(snap["packaged"])
        self.assertEqual(snap["status"], "held")
        (self.b / "ops").mkdir()
        (self.b / "ops" / "wallet_lease.json").write_text(json.dumps(snap), encoding="utf-8")
        with self.assertRaises(wallet_lease.ForeignLeaseError):
            wallet_lease.acquire_lease(WALLET, "EXIT_ONLY", self.b)


if __name__ == "__main__":
    unittest.main()
