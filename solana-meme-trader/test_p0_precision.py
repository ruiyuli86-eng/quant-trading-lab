#!/usr/bin/env python3
"""P0 precision tests and FIONA / mihao false take-profit regression."""
from __future__ import annotations

import unittest
from decimal import Decimal

import risk
from amounts import PrecisionError, avg_price_sol, multiple, raw_to_ui, require_decimals, ui_to_raw

# Historical fills from original_records/trades.jsonl (raw token amounts).
FIONA_MINT = "FionaDemoMint1111111111111111111111111111111"
FIONA_RAW = 12_928_992_467
FIONA_SOLD = 11_636_093_219
FIONA_REMAINING = 1_292_899_248
FIONA_DECIMALS = 6
FIONA_COST = Decimal("0.1")
# Mid-price used when the false TP fired (~15s after entry), near the
# later recorded last_price_sol on the leftover tail.
FIONA_PRICE_THEN = Decimal("7.326e-6")
# Exact recorded (buggy) average from trades.jsonl line 1.
FIONA_RECORDED_BUGGY_AVG = 7.734554742393138e-12

MIHAO_MINT = "MihaoDemoMint1111111111111111111111111111111"
MIHAO_RAW = 1_424_287_741
MIHAO_DECIMALS = 6
MIHAO_COST = Decimal("0.1")
MIHAO_PRICE = Decimal("6.856e-5")
MIHAO_RECORDED_BUGGY_AVG = 7.021053198828312e-11

DOPE_RAW = 9_146_578_511
DOPE_DECIMALS = 6
DOPE_COST = Decimal("0.1")
DOPE_RECORDED_CORRECT_AVG = 1.0933049979261257e-05


class TestDecimalsContract(unittest.TestCase):
    def test_require_decimals_rejects_unknown(self):
        for bad in (None, "", False):
            with self.subTest(bad=bad):
                with self.assertRaises(PrecisionError):
                    require_decimals(bad)

    def test_zero_decimals_is_valid(self):
        self.assertEqual(require_decimals(0), 0)
        self.assertEqual(raw_to_ui(42, 0), Decimal(42))

    def test_out_of_range_rejected(self):
        with self.assertRaises(PrecisionError):
            require_decimals(-1)
        with self.assertRaises(PrecisionError):
            require_decimals(19)

    def test_avg_price_refuses_unknown_decimals(self):
        with self.assertRaises(PrecisionError):
            avg_price_sol(0.1, FIONA_RAW, None)

    def test_jupiter_out_amount_ui_refuses_unknown(self):
        import jupiter

        with self.assertRaises(Exception):
            jupiter.out_amount_ui(FIONA_RAW, None)


class TestFionaMihaoRegression(unittest.TestCase):
    def test_fiona_wrong_raw_as_ui_is_a_million_times_off(self):
        wrong = FIONA_COST / Decimal(FIONA_RAW)
        right = avg_price_sol(FIONA_COST, FIONA_RAW, FIONA_DECIMALS)
        self.assertAlmostEqual(float(wrong), FIONA_RECORDED_BUGGY_AVG, places=20)
        self.assertEqual(raw_to_ui(FIONA_RAW, FIONA_DECIMALS), Decimal("12928.992467"))
        ratio = right / wrong
        self.assertEqual(ratio, Decimal(10) ** FIONA_DECIMALS)
        self.assertEqual(ratio, Decimal(1_000_000))
        # The recorded buggy average from trades.jsonl matches cost/raw.
        self.assertAlmostEqual(float(right), 7.734554742393138e-06, places=18)

    def test_fiona_buggy_avg_triggers_all_take_profits(self):
        wrong_avg = float(FIONA_COST / Decimal(FIONA_RAW))
        price = float(FIONA_PRICE_THEN)
        plan = risk.plan_exits(
            wrong_avg, wrong_avg, price, FIONA_RAW, FIONA_RAW, False, False, False, False
        )
        self.assertGreater(plan.multiple, 100_000)
        self.assertGreater(plan.multiple, 5)
        self.assertTrue(plan.tp2_done and plan.tp3_done and plan.tp5_done)
        self.assertEqual([s.reason for s in plan.sells], ["tp2", "tp3", "tp5"])
        sold = sum(s.amount for s in plan.sells)
        self.assertEqual(sold, FIONA_SOLD)
        self.assertEqual(FIONA_RAW - sold, FIONA_REMAINING)
        self.assertFalse(plan.close_all)

    def test_fiona_fixed_avg_does_not_trigger_ladder(self):
        right_avg = float(avg_price_sol(FIONA_COST, FIONA_RAW, FIONA_DECIMALS))
        price = float(FIONA_PRICE_THEN)
        plan = risk.plan_exits(
            right_avg, right_avg, price, FIONA_RAW, FIONA_RAW, False, False, False, False
        )
        self.assertAlmostEqual(plan.multiple, price / right_avg, places=12)
        self.assertLess(plan.multiple, 1.05)
        self.assertGreater(plan.multiple, 0.8)
        self.assertEqual(plan.sells, [])
        self.assertFalse(plan.tp2_done or plan.tp3_done or plan.tp5_done)
        self.assertFalse(plan.trailing_active)

    def test_mihao_wrong_raw_as_ui_is_a_million_times_off(self):
        wrong = MIHAO_COST / Decimal(MIHAO_RAW)
        right = avg_price_sol(MIHAO_COST, MIHAO_RAW, MIHAO_DECIMALS)
        self.assertAlmostEqual(float(wrong), MIHAO_RECORDED_BUGGY_AVG, places=20)
        self.assertEqual(right / wrong, Decimal(1_000_000))
        self.assertAlmostEqual(float(right), 7.021053198828312e-05, places=18)

    def test_mihao_buggy_avg_triggers_all_take_profits(self):
        wrong_avg = float(MIHAO_COST / Decimal(MIHAO_RAW))
        plan = risk.plan_exits(
            wrong_avg, wrong_avg, float(MIHAO_PRICE), MIHAO_RAW, MIHAO_RAW, False, False, False, False
        )
        self.assertGreater(plan.multiple, 100_000)
        self.assertTrue(plan.tp2_done and plan.tp3_done and plan.tp5_done)
        self.assertEqual([s.reason for s in plan.sells], ["tp2", "tp3", "tp5"])

    def test_mihao_fixed_avg_does_not_trigger_ladder(self):
        right_avg = float(avg_price_sol(MIHAO_COST, MIHAO_RAW, MIHAO_DECIMALS))
        plan = risk.plan_exits(
            right_avg, right_avg, float(MIHAO_PRICE), MIHAO_RAW, MIHAO_RAW, False, False, False, False
        )
        self.assertLess(plan.multiple, 1.05)
        self.assertEqual(plan.sells, [])
        self.assertFalse(plan.tp2_done)

    def test_dope_recorded_avg_already_used_ui_amount(self):
        right = avg_price_sol(DOPE_COST, DOPE_RAW, DOPE_DECIMALS)
        self.assertAlmostEqual(float(right), DOPE_RECORDED_CORRECT_AVG, places=18)
        # Confirm it is NOT the raw-as-ui value.
        wrong = float(DOPE_COST / Decimal(DOPE_RAW))
        self.assertNotAlmostEqual(float(right), wrong, places=8)

    def test_round_trip_ui_raw(self):
        ui = raw_to_ui(FIONA_RAW, 6)
        self.assertEqual(ui_to_raw(ui, 6), FIONA_RAW)


if __name__ == "__main__":
    unittest.main(verbosity=2)
