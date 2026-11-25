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

    def run_all(self, qty, sizing, entry=ENTRY, tp=TP, target=TARGET):
        stored = {"limit_price": float(entry), "tp_price": float(tp)}
        sc.check_inputs(1, entry, tp, target, stored, target)
        sc.check_recompute(2, "XYZUSDT", entry, tp, target, qty, sizing)
        sc.check_profit(3, "XYZUSDT", entry, tp, target, qty, sizing)
        sc.check_payload(4, "XYZUSDT", entry, qty)

    def test_correct_sizing_passes(self):
        qty, sizing = sized()
        self.assertEqual(qty, D("7.6"))
        self.run_all(qty, sizing)

    def test_wrong_qty_fails_recompute_and_profit(self):
        qty, sizing = sized()
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 2/5"):
            sc.check_recompute(2, "XYZUSDT", ENTRY, TP, TARGET, qty + D("1"), sizing)
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 3/5"):
            sc.check_profit(3, "XYZUSDT", ENTRY, TP, TARGET, qty + D("1"), sizing)

    def test_stale_inputs_fail(self):
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5"):
            sc.check_inputs(1, ENTRY, TP, TARGET, {"limit_price": 99, "tp_price": 101.3}, TARGET)
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 1/5"):
            sc.check_inputs(1, ENTRY, TP, TARGET,
                            {"limit_price": 100, "tp_price": 101.3}, D("20"))

    def test_minimum_raise_tolerates_extra_profit(self):
        qty, sizing = sized(target=D("0.01"))
        self.assertEqual(sizing["bumped_to"], "min_qty")
        self.assertGreater(qty * abs(TP - ENTRY), D("0.01"))
        self.run_all(qty, sizing, target=D("0.01"))

    def test_min_notional_raise_tolerated(self):
        info = dict(INFO, min_notional=D("1000"))
        with mock.patch.dict(ex._instruments, {"XYZUSDT": info}):
            qty, sizing = sized()
            self.assertEqual(sizing["bumped_to"], "min_notional")
            self.run_all(qty, sizing)

    def test_payload_mismatch_fails(self):
        with self.assertRaisesRegex(sc.SizingCheckError, r"check 4/5"):
            sc.check_payload(4, "XYZUSDT", ENTRY, D("7.55"))  # off the lot step

    def test_resting_order_matches(self):
        order = {"qty": "7.6", "price": "100.00"}
        with mock.patch.object(ex, "open_orders", return_value={"o1": order}):
            self.assertTrue(sc.check_resting_order(5, "XYZUSDT", "o1", ENTRY, D("7.6")))

    def test_resting_order_mismatch_fails(self):
        order = {"qty": "7.5", "price": "100.00"}
        with mock.patch.object(ex, "open_orders", return_value={"o1": order}):
            with self.assertRaisesRegex(sc.SizingCheckError, r"check 5/5"):
                sc.check_resting_order(5, "XYZUSDT", "o1", ENTRY, D("7.6"))

    def test_resting_order_falls_back_to_history_then_unverified(self):
        with mock.patch.object(ex, "open_orders", return_value={}), \
                mock.patch.object(ex, "order_state", return_value={"qty": "7.6", "price": "100"}):
            self.assertTrue(sc.check_resting_order(5, "XYZUSDT", "o1", ENTRY, D("7.6")))
        with mock.patch.object(ex, "open_orders", return_value={}), \
                mock.patch.object(ex, "order_state", return_value={}):
            self.assertFalse(sc.check_resting_order(5, "XYZUSDT", "o1", ENTRY, D("7.6")))


if __name__ == "__main__":
    unittest.main()
