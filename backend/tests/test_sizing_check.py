"""Run from backend/: python -m unittest discover -s tests -v

The exchange is mocked; no network, credentials or live orders are used.
"""

import os
import sys
import unittest
from decimal import Decimal as D
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import exchange as ex  # noqa: E402
import sizing_check as sc  # noqa: E402

INFO = {
    "symbol": "XYZUSDT", "qty_step": D("0.1"), "min_qty": D("0.1"),
    "max_qty": D("1000"), "min_notional": D("5"), "tick_size": D("0.01"),
    "max_leverage": D("50"),
}
ENTRY, TP, TARGET = D("100"), D("101.3"), D("10")


def sized(entry=ENTRY, tp=TP, target=TARGET):
    return ex.size_position("XYZUSDT", entry, tp, target)


class SizingCheckTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(ex._instruments, {"XYZUSDT": INFO})
        patcher.start()
        self.addCleanup(patcher.stop)

    def presubmit(self, qty, sizing, entry=ENTRY, tp=TP, target=TARGET, current=None):
        stored = {"limit_price": float(entry), "tp_price": float(tp)}
        sc.check_presubmit("XYZUSDT", entry, tp, target, qty, sizing, stored,
                           target if current is None else current)

    def test_correct_sizing_passes(self):
        qty, sizing = sized()
        self.assertEqual(qty, D("7.6"))
        self.presubmit(qty, sizing)

    def test_wrong_qty_fails(self):
        qty, sizing = sized()
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5 \(pre_placement\)"):
            self.presubmit(qty + D("1"), sizing)

    def test_stale_inputs_fail(self):
        qty, sizing = sized()
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5"):
            sc.check_presubmit("XYZUSDT", ENTRY, TP, TARGET, qty, sizing,
                               {"limit_price": 99, "tp_price": 101.3}, TARGET)
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5"):
            self.presubmit(qty, sizing, current=D("20"))

    def test_minimum_raise_tolerates_extra_profit(self):
        qty, sizing = sized(target=D("0.01"))
        self.assertEqual(sizing["bumped_to"], "min_qty")
        self.assertGreater(qty * abs(TP - ENTRY), D("0.01"))
        self.presubmit(qty, sizing, target=D("0.01"))

    def test_min_notional_raise_tolerated(self):
        info = dict(INFO, min_notional=D("1000"))
        with mock.patch.dict(ex._instruments, {"XYZUSDT": info}):
            qty, sizing = sized()
            self.assertEqual(sizing["bumped_to"], "min_notional")
            self.presubmit(qty, sizing)

    def test_max_qty_cap_below_target_fails(self):
        info = dict(INFO, max_qty=D("5"))
        with mock.patch.dict(ex._instruments, {"XYZUSDT": info}):
            qty, sizing = sized()
            self.assertEqual(sizing["bumped_to"], "max_qty")
            with self.assertRaisesRegex(sc.SizingCheckError, r"max qty"):
                self.presubmit(qty, sizing)

    def test_open_profit_at_max_qty_below_target_fails(self):
        info = dict(INFO, max_qty=D("5"))
        with mock.patch.dict(ex._instruments, {"XYZUSDT": info}):
            with self.assertRaisesRegex(sc.SizingCheckError, r"check 5"):
                sc.check_open_profit("XYZUSDT", D("5"), ENTRY, TP, TARGET)

    def test_payload_mismatch_fails(self):
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5"):
            sc.check_payload(1, "XYZUSDT", ENTRY, D("7.55"))  # off the lot step

    def test_resting_order_matches(self):
        order = {"qty": "7.6", "price": "100.00"}
        with mock.patch.object(ex, "open_orders", return_value={"o1": order}):
            self.assertTrue(sc.check_resting_order(2, "XYZUSDT", "o1", ENTRY, D("7.6")))

    def test_resting_order_mismatch_fails(self):
        order = {"qty": "7.5", "price": "100.00"}
        with mock.patch.object(ex, "open_orders", return_value={"o1": order}):
            with self.assertRaisesRegex(sc.SizingCheckError, r"check 2/5 \(order_accepted\)"):
                sc.check_resting_order(2, "XYZUSDT", "o1", ENTRY, D("7.6"))

    def test_resting_order_falls_back_to_history_then_unverified(self):
        with mock.patch.object(ex, "open_orders", return_value={}), \
                mock.patch.object(ex, "order_state", return_value={"qty": "7.6", "price": "100"}):
            self.assertTrue(sc.check_resting_order(2, "XYZUSDT", "o1", ENTRY, D("7.6")))
        with mock.patch.object(ex, "open_orders", return_value={}), \
                mock.patch.object(ex, "order_state", return_value={}):
            self.assertFalse(sc.check_resting_order(2, "XYZUSDT", "o1", ENTRY, D("7.6")))

    def test_topup_plan_respects_minimums(self):
        self.assertEqual(sc.topup_plan("XYZUSDT", ENTRY, D("2.55"))[0], D("2.5"))
        qty, reason = sc.topup_plan("XYZUSDT", ENTRY, D("0.04"))
        self.assertIsNone(qty)
        self.assertIn("lot step", reason)
        info = dict(INFO, min_qty=D("1"))
        with mock.patch.dict(ex._instruments, {"XYZUSDT": info}):
            qty, reason = sc.topup_plan("XYZUSDT", ENTRY, D("0.5"))
            self.assertIsNone(qty)
            self.assertIn("minimum order qty", reason)

    def test_leg_problems(self):
        orders = {
            "tp1": {"qty": "7.6", "price": "101.30"},
            "sl1": {"qty": "7.0", "triggerPrice": "99.00"},
        }
        legs = {"tp": "tp1", "sl": "sl1"}
        prices = {"tp": D("101.3"), "sl": D("99")}
        wrong, missing = sc.leg_problems("XYZUSDT", D("7.6"), orders, legs, prices)
        self.assertEqual([(w[0], w[2]) for w in wrong], [("sl", D("7.0"))])
        self.assertEqual(missing, [])
        _, missing = sc.leg_problems("XYZUSDT", D("7.6"), {}, legs, prices)
        self.assertEqual(missing, ["tp", "sl"])

    def test_open_profit_below_target_fails(self):
        sc.check_open_profit("XYZUSDT", D("7.6"), ENTRY, TP, TARGET)
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 5/5 \(open\)"):
            sc.check_open_profit("XYZUSDT", D("5"), ENTRY, TP, TARGET)


if __name__ == "__main__":
    unittest.main()
