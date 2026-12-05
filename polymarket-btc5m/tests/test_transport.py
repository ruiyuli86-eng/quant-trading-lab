from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from eth_account import Account

from polymarket_btc5m.config import MARKET_CAP
from polymarket_btc5m.transport import (
    LivePostBlocked,
    cancel_order,
    cash_commitment,
    prepare_limit_order,
    post_signed_order,
    readiness_blockers,
    resolve_exchange_route,
    sanitize,
    signed_order_payload,
    write_headers,
)


# Throw-away fixture wallets generated at import time: nothing here is a real account.
ACTIVE_SIGNER = Account.create().address.lower()
ACTIVE_FUNDER = Account.create().address.lower()


class OrderTransportTest(TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"POLY_SIGNER_ADDRESS": ACTIVE_SIGNER, "POLY_FUNDER_ADDRESS": ACTIVE_FUNDER})
        env.start()
        self.addCleanup(env.stop)

    def test_cash_commitment_and_market_cap(self):
        self.assertEqual(cash_commitment("BUY", "2000000", "5000000", 0), Decimal("2.000000"))
        self.assertEqual(cash_commitment("BUY", "2000000", "5000000", "0.01"), Decimal("2.020000"))
        with self.assertRaisesRegex(ValueError, "market cap"):
            prepare_limit_order(
                token_id="1",
                side="BUY",
                price=0.5,
                size=30,
                tick_size="0.01",
                exchange_version=2,
            )

    def test_official_profile_rejects_other_wallets(self):
        with self.assertRaisesRegex(ValueError, "active Type 3"):
            prepare_limit_order(
                token_id="1",
                side="BUY",
                price=0.4,
                size=2,
                tick_size="0.01",
                exchange_version=2,
                signer="0x" + "1" * 40,
                funder="0x" + "2" * 40,
            )

    def test_type3_signature_and_payload_keep_secrets_out(self):
        account = Account.create()
        funder = Account.create().address
        prepared = prepare_limit_order(
            token_id="1",
            side="BUY",
            price=0.4,
            size=2,
            tick_size="0.01",
            exchange_version=2,
            signer=account.address,
            funder=funder,
            official_profile=False,
            signing_key=account.key.hex(),
        )
        self.assertTrue(prepared["signed"])
        self.assertEqual(prepared["decision"], "NO TRADE")
        self.assertEqual(prepared["maker"].lower(), funder.lower())
        self.assertEqual(prepared["order_signer"].lower(), funder.lower())
        self.assertEqual(prepared["eoa_signer"].lower(), account.address.lower())
        self.assertLessEqual(Decimal(prepared["cash_with_fees"]), MARKET_CAP)
        payload = signed_order_payload(prepared, "fixture-key")
        self.assertEqual(payload["owner"], "fixture-key")
        self.assertEqual(payload["orderType"], "GTC")
        self.assertEqual(payload["order"]["signatureType"], 3)
        self.assertTrue(payload["order"]["signature"].startswith("0x"))
        public = sanitize(prepared)
        rendered = str(public) + str(payload)
        self.assertNotIn(account.key.hex(), rendered)
        self.assertNotIn("signing_key", public)
        self.assertTrue(all(not key.startswith("_") for key in public))
        prepared["_typed_data"]["message"]["makerAmount"] += 1
        from polymarket_btc5m.transport import wrap_poly_1271_signature, poly_1271_digest
        builder = prepared["_exchange_builder"]
        with self.assertRaises(ValueError):
            write_headers(account.address, "k", "s", "p", "POST", "/cancel-all", "{}")
        other = builder.build_order_signature(prepared["_typed_data"])
        self.assertNotEqual(other, payload["order"]["signature"])

    def test_live_post_and_cancel_stay_gated(self):
        account = Account.create()
        funder = Account.create().address
        prepared = prepare_limit_order(
            token_id="1",
            side="BUY",
            price=0.4,
            size=2,
            tick_size="0.01",
            exchange_version=2,
            signer=account.address,
            funder=funder,
            official_profile=False,
            signing_key=account.key.hex(),
        )
        creds = (account.address, "fixture-key", "fixture-secret", "fixture-pass")
        with self.assertRaises(LivePostBlocked):
            post_signed_order(creds, prepared, confirm_live=False)
        with TemporaryDirectory() as folder:
            stop = Path(folder) / "STOP_MICRO_LIVE"
            stop.write_text("Manual stop", encoding="utf-8")
            with self.assertRaises(LivePostBlocked) as raised:
                post_signed_order(creds, prepared, confirm_live=True, stop_path=stop)
            message = str(raised.exception)
            self.assertIn("LOCAL_EMERGENCY_STOP_MARKER", message)
            self.assertIn("PRODUCTION_EXECUTION_DISABLED", message)
        with self.assertRaises(LivePostBlocked):
            cancel_order(creds, "0x" + "a" * 64, confirm_cancel=False)
        blockers = readiness_blockers()
        self.assertIn("PRODUCTION_EXECUTION_DISABLED", blockers)
        self.assertFalse(any("fixture-secret" in item for item in blockers))

    def test_write_headers_hmac_is_method_specific(self):
        # synthetic, valid urlsafe-base64 fixture secret generated on the fly
        import base64
        secret = base64.urlsafe_b64encode(b"synthetic authentication fixture").decode()
        body = '{"orderID":"' + ("0x" + "a" * 64) + '"}'
        post = write_headers(ACTIVE_SIGNER, "fixture", secret, "pass", "POST", "/order", body, timestamp=1700000000)
        delete = write_headers(ACTIVE_SIGNER, "fixture", secret, "pass", "DELETE", "/order", body, timestamp=1700000000)
        self.assertNotEqual(post["POLY_SIGNATURE"], delete["POLY_SIGNATURE"])
        self.assertEqual(post["POLY_ADDRESS"], ACTIVE_SIGNER)
        self.assertEqual(post["POLY_API_KEY"], "fixture")
        with self.assertRaises(ValueError):
            write_headers(ACTIVE_SIGNER, "fixture", secret, "pass", "POST", "/auth/api-key", body)
        with self.assertRaises(ValueError):
            write_headers(ACTIVE_SIGNER, "fixture", secret, "pass", "DELETE", "/cancel-all", body)

    def test_official_exchange_routing(self):
        from py_clob_client_v2.config import get_contract_config

        config = get_contract_config(137)
        ctf = resolve_exchange_route(book={"neg_risk": False})
        self.assertEqual(ctf["market_protocol"], "v1")
        self.assertEqual(ctf["exchange_version"], 2)
        self.assertEqual(ctf["exchange"].lower(), config.exchange_v2.lower())
        self.assertEqual(
            resolve_exchange_route(market_version="v1", neg_risk=False)["exchange"].lower(),
            config.exchange_v2.lower(),
        )
        neg = resolve_exchange_route(book={"version": "v1", "neg_risk": True})
        self.assertEqual(neg["exchange_version"], 2)
        self.assertTrue(neg["neg_risk"])
        self.assertEqual(neg["exchange"].lower(), config.neg_risk_exchange_v2.lower())
        v2 = resolve_exchange_route(book={"version": "v2", "min_order_size": "5"})
        self.assertEqual(v2["market_protocol"], "v2")
        self.assertEqual(v2["exchange_version"], 3)
        self.assertEqual(v2["exchange"].lower(), config.exchange_v3.lower())
        prepared = prepare_limit_order(
            token_id="1",
            side="BUY",
            price=0.4,
            size=2,
            tick_size="0.01",
            book={"neg_risk": False, "tick_size": "0.01"},
        )
        self.assertEqual(prepared["market_protocol"], "v1")
        self.assertEqual(prepared["exchange_version"], 2)
        self.assertEqual(prepared["exchange"].lower(), config.exchange_v2.lower())
        self.assertFalse(prepared["signed"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            prepare_limit_order(
                token_id="1",
                side="BUY",
                price=0.4,
                size=2,
                tick_size="0.01",
                exchange_version=3,
                book={"neg_risk": False},
            )
        with self.assertRaisesRegex(ValueError, "Unsupported market version"):
            resolve_exchange_route(market_version="v9")
        with self.assertRaisesRegex(ValueError, "missing neg_risk"):
            resolve_exchange_route(book={})
