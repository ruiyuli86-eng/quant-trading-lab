from unittest import TestCase
from unittest.mock import patch

from polymarket_btc5m import dry_run, market


class MarketTest(TestCase):
    def test_window_start_aligns_to_five_minutes(self):
        self.assertEqual(market.window_start(1_700_000_123), 1_700_000_100)
        self.assertEqual(market.window_slug(1_700_000_100), "btc-updown-5m-1700000100")

    def test_up_token_selection_handles_json_strings(self):
        payload = {"clobTokenIds": '["111", "222"]', "outcomes": '["Down", "Up"]'}
        token, outcomes = market.up_token(payload)
        self.assertEqual(token, "222")
        self.assertEqual(outcomes, ["down", "up"])

    def test_best_ask_is_minimum_price(self):
        book = {"asks": [{"price": "0.55", "size": "3"}, {"price": "0.52", "size": "9"}]}
        self.assertEqual(market.best_ask(book), 0.52)
        self.assertIsNone(market.best_ask({"asks": []}))

    def test_current_market_with_mocked_http(self):
        def fake(url, params=None):
            if "gamma" in url:
                return [{"question": "BTC Up or Down?", "clobTokenIds": '["7","8"]', "outcomes": '["Up","Down"]',
                         "conditionId": "0xabc", "acceptingOrders": True}]
            if url.endswith("/tick-size"):
                return {"minimum_tick_size": 0.01}
            if url.endswith("/fee-rate"):
                return {"base_fee": 0}
            if url.endswith("/book"):
                return {"asks": [{"price": "0.51", "size": "10"}], "min_order_size": "5", "tick_size": "0.01"}
            if url.endswith("/neg-risk"):
                return {"neg_risk": False}
            raise AssertionError(url)

        with patch.object(market, "get_json", side_effect=fake):
            info = market.current_market(now=1_700_000_123)
        self.assertEqual(info["token_id"], "7")
        self.assertEqual(info["best_ask"], 0.51)
        self.assertEqual(info["slug"], "btc-updown-5m-1700000100")

    def test_dry_run_price_stays_below_best_ask(self):
        price, size = dry_run.choose_price_and_size({"tick_size": "0.01", "best_ask": 0.30, "min_order_size": "5"})
        self.assertAlmostEqual(price, 0.29)
        self.assertEqual(size, 5.0)
        self.assertEqual(dry_run.fee_rate_from({"fee_rate_bps": 100}), 0.01)
