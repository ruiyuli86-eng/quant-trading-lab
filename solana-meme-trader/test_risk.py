#!/usr/bin/env python3
"""Unit tests for risk rules: circuit breaker, max positions, TP/SL ladder."""
from __future__ import annotations

import unittest

import risk


class TestOpenGates(unittest.TestCase):
    def test_daily_loss_limit_blocks_at_0_3(self):
        ok, reason = risk.can_open_position(1.0, 0.1, 0.02, 0, 3, -0.3, 0.3)
        self.assertFalse(ok)
        self.assertEqual(reason, "daily_loss_limit")
        self.assertTrue(risk.circuit_breaker_on(-0.3, 0.3))
        self.assertTrue(risk.circuit_breaker_on(-0.31, 0.3))

    def test_daily_loss_just_under_limit_allows(self):
        ok, reason = risk.can_open_position(1.0, 0.1, 0.02, 0, 3, -0.299, 0.3)
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertFalse(risk.circuit_breaker_on(-0.299, 0.3))

    def test_max_three_positions(self):
        ok, reason = risk.can_open_position(1.0, 0.1, 0.02, 3, 3, 0.0, 0.3)
        self.assertFalse(ok)
        self.assertEqual(reason, "max_open_positions")
        ok, reason = risk.can_open_position(1.0, 0.1, 0.02, 2, 3, 0.0, 0.3)
        self.assertTrue(ok)

    def test_reserve_and_buy_size(self):
        # 0.11 SOL cannot cover 0.1 buy + 0.02 reserve
        ok, reason = risk.can_open_position(0.11, 0.1, 0.02, 0, 3, 0.0, 0.3)
        self.assertFalse(ok)
        self.assertEqual(reason, "insufficient_balance")
        ok, reason = risk.can_open_position(0.12, 0.1, 0.02, 0, 3, 0.0, 0.3)
        self.assertTrue(ok)

    def test_circuit_breaker_does_not_prevent_existing_logic(self):
        # plan_exits still works when breaker is on (checked only at open)
        plan = risk.plan_exits(1.0, 1.0, 0.7, 1000, 1000, False, False, False, False)
        self.assertTrue(plan.sells)
        self.assertEqual(plan.sells[0].reason, "sl_hard")


class TestTPSL(unittest.TestCase):
    def setUp(self):
        self.original = 1_000_000

    def test_no_action_around_entry(self):
        plan = risk.plan_exits(1.0, 1.0, 1.05, self.original, self.original, False, False, False, False)
        self.assertEqual(plan.sells, [])
        self.assertAlmostEqual(plan.sl_price, 0.70)
        self.assertFalse(plan.trailing_active)
        self.assertAlmostEqual(plan.peak_price, 1.05)

    def test_hard_stop_minus_30(self):
        plan = risk.plan_exits(1.0, 1.0, 0.70, self.original, self.original, False, False, False, False)
        self.assertEqual(len(plan.sells), 1)
        self.assertEqual(plan.sells[0].reason, "sl_hard")
        self.assertEqual(plan.sells[0].amount, self.original)
        self.assertTrue(plan.close_all)
        # just above hard stop should hold
        plan2 = risk.plan_exits(1.0, 1.0, 0.701, self.original, self.original, False, False, False, False)
        self.assertEqual(plan2.sells, [])

    def test_2x_sells_50_and_raises_stop(self):
        plan = risk.plan_exits(1.0, 1.0, 2.0, self.original, self.original, False, False, False, False)
        self.assertTrue(plan.tp2_done)
        self.assertFalse(plan.tp3_done)
        self.assertTrue(plan.trailing_active)
        self.assertEqual([s.reason for s in plan.sells], ["tp2"])
        self.assertEqual(plan.sells[0].amount, 500_000)
        # sl = max(breakeven 1.0, peak 2.0 * 0.75 = 1.5) = 1.5
        self.assertAlmostEqual(plan.sl_price, 1.5)

    def test_2x_with_higher_peak_uses_retrace(self):
        plan = risk.plan_exits(1.0, 2.2, 2.2, self.original, self.original, False, False, False, False)
        self.assertAlmostEqual(plan.sl_price, max(1.0, 2.2 * 0.75))
        self.assertAlmostEqual(plan.sl_price, 1.65)

    def test_3x_sells_25(self):
        plan = risk.plan_exits(1.0, 3.0, 3.0, self.original, 500_000, True, False, False, True)
        self.assertTrue(plan.tp3_done)
        self.assertEqual([s.reason for s in plan.sells], ["tp3"])
        self.assertEqual(plan.sells[0].amount, 250_000)
        self.assertAlmostEqual(plan.sl_price, max(1.0, 3.0 * 0.75))

    def test_5x_sells_15_keeps_10(self):
        plan = risk.plan_exits(1.0, 5.0, 5.0, self.original, 250_000, True, True, False, True)
        self.assertTrue(plan.tp5_done)
        self.assertEqual([s.reason for s in plan.sells], ["tp5"])
        self.assertEqual(plan.sells[0].amount, 150_000)
        remaining = 250_000 - 150_000
        self.assertEqual(remaining, 100_000)  # 10% of original
        self.assertAlmostEqual(plan.sl_price, 5.0 * 0.75)

    def test_jump_to_5x_combines_all_ladders(self):
        plan = risk.plan_exits(1.0, 1.0, 5.5, self.original, self.original, False, False, False, False)
        self.assertTrue(plan.tp2_done and plan.tp3_done and plan.tp5_done)
        self.assertTrue(plan.trailing_active)
        self.assertEqual([s.reason for s in plan.sells], ["tp2", "tp3", "tp5"])
        self.assertEqual(sum(s.amount for s in plan.sells), 900_000)
        self.assertFalse(plan.close_all)
        self.assertAlmostEqual(plan.sl_price, 5.5 * 0.75)

    def test_trailing_stop_after_2x(self):
        # already took 2x, peak 2.4, price drops to 1.79 (< 2.4*0.75=1.8) -> sell rest
        plan = risk.plan_exits(1.0, 2.4, 1.79, self.original, 500_000, True, False, False, True)
        self.assertEqual([s.reason for s in plan.sells], ["sl_trail"])
        self.assertEqual(plan.sells[0].amount, 500_000)
        self.assertTrue(plan.close_all)
        # 1.81 should still hold
        plan2 = risk.plan_exits(1.0, 2.4, 1.81, self.original, 500_000, True, False, False, True)
        self.assertEqual(plan2.sells, [])
        self.assertAlmostEqual(plan2.sl_price, 1.8)

    def test_trailing_never_below_breakeven(self):
        # peak only 1.2 after 2x somehow (shouldn't happen at exact 2x), sl = max(1, 1.2*0.75=0.9)=1.0
        sl = risk.stop_price(1.0, 1.2, True)
        self.assertAlmostEqual(sl, 1.0)

    def test_allocated_cost(self):
        self.assertAlmostEqual(risk.allocated_cost_sol(0.1, 1000, 500), 0.05)
        self.assertAlmostEqual(risk.allocated_cost_sol(0.1, 1000, 1000), 0.1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
