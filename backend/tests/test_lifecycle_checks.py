"""Lifecycle behaviour of the five entry checks, with Bybit fully mocked.

Run from backend/: python -m unittest discover -s tests -v
A temporary SQLite file is used; ex.call is replaced so nothing can reach Bybit.
"""

import os
import sys
import tempfile
import unittest
from decimal import Decimal as D
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import db  # noqa: E402
import exchange as ex  # noqa: E402
import executor  # noqa: E402
import monitor  # noqa: E402

INFO = {
    "symbol": "XYZUSDT", "qty_step": D("0.1"), "min_qty": D("0.1"),
    "max_qty": D("1000"), "min_notional": D("5"), "tick_size": D("0.01"),
    "max_leverage": D("50"),
}
ENTRY, TP, SL = D("100"), D("101.3"), D("99")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            mock.patch.object(db, "DB_PATH", os.path.join(tmp.name, "t.db")),
            mock.patch.dict(ex._instruments, {"XYZUSDT": INFO}),
            mock.patch.object(ex, "call", side_effect=AssertionError("live call")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()
        self.trade_id = db.insert_trade({
            "symbol": "XYZUSDT", "side": "Buy", "status": "pending",
            "limit_price": float(ENTRY), "tp_price": float(TP), "sl_price": float(SL),
            "target_profit": 10.0, "qty": 7.6, "leverage": 10,
        })

    def checks(self):
        return {c["number"]: c for c in db.list_checks(self.trade_id)}

    def trade(self):
        return db.get_trade(self.trade_id)


class RestingOrderTests(Base):
    def verify(self):
        return executor._verify_resting(
            self.trade_id, "XYZUSDT", "o1", ENTRY, D("7.6"), 10
        )

    def test_matching_order_is_recorded_as_pass(self):
        order = {"qty": "7.6", "price": "100.00"}
        with mock.patch.object(ex, "open_orders", return_value={"o1": order}):
            self.assertTrue(self.verify())
        self.assertEqual(self.checks()[2]["result"], "pass")
        self.assertEqual(self.checks()[2]["stage"], "order_accepted")

    def test_wrong_qty_is_amended_in_place(self):
        bad = {"o1": {"qty": "7.0", "price": "100.00"}}
        good = {"o1": {"qty": "7.6", "price": "100.00"}}
        with mock.patch.object(ex, "open_orders", side_effect=[bad, good]), \
                mock.patch.object(ex, "amend_order") as amend:
            self.assertTrue(self.verify())
        amend.assert_called_once_with("XYZUSDT", "o1", qty=D("7.6"), price=ENTRY)
        self.assertEqual(self.checks()[2]["result"], "corrected")

    def test_third_readback_can_correct_the_order(self):
        bad = {"o1": {"qty": "7.0", "price": "100.00"}}
        good = {"o1": {"qty": "7.6", "price": "100.00"}}
        with mock.patch.object(ex, "open_orders", side_effect=[bad, bad, good]), \
                mock.patch.object(ex, "amend_order") as amend:
            self.assertTrue(self.verify())
        self.assertEqual(amend.call_count, 2)
        self.assertEqual(self.checks()[2]["result"], "corrected")

    def test_unfixable_order_is_cancelled_and_trade_failed(self):
        bad = {"o1": {"qty": "7.0", "price": "100.00"}}
        # Three read-backs all show the wrong quantity, then the cancel is confirmed.
        with mock.patch.object(ex, "open_orders", side_effect=[bad, bad, bad, {}]), \
                mock.patch.object(ex, "order_state", return_value={
                    "cumExecQty": "0", "orderStatus": "Cancelled"}), \
                mock.patch.object(ex, "amend_order") as amend, \
                mock.patch.object(ex, "cancel", return_value=True) as cancel:
            self.assertFalse(self.verify())
        self.assertEqual(amend.call_count, 2)
        cancel.assert_called_once_with("XYZUSDT", "o1")
        self.assertEqual(self.trade()["status"], "failed")
        self.assertEqual(self.checks()[2]["result"], "fail")

    def test_unconfirmed_cancel_keeps_trade_tracked_and_flagged(self):
        bad = {"o1": {"qty": "7.0", "price": "100.00"}}
        with mock.patch.object(ex, "open_orders", return_value=bad), \
                mock.patch.object(ex, "amend_order", side_effect=ex.BybitError("no")), \
                mock.patch.object(ex, "cancel", return_value=False) as cancel:
            self.assertTrue(self.verify())
        self.assertEqual(cancel.call_count, 3)
        trade = self.trade()
        self.assertEqual(trade["status"], "pending")
        self.assertIn("cancel NOT confirmed", trade["error"])

    def test_readback_failure_is_unverified_not_fatal(self):
        with mock.patch.object(ex, "open_orders", side_effect=ex.BybitError("down")):
            self.assertTrue(self.verify())
        self.assertEqual(self.checks()[2]["result"], "unverified")

    def test_wrong_order_with_fill_is_left_for_monitor(self):
        db.update_trade(self.trade_id, {"entry_order_id": "o1"})
        bad = {"o1": {"qty": "7.0", "price": "100.00"}}
        with mock.patch.object(ex, "open_orders", side_effect=[bad, bad, bad, {}]), \
                mock.patch.object(ex, "order_state", return_value={
                    "cumExecQty": "5.1", "avgPrice": "100",
                    "orderStatus": "PartiallyFilledCanceled"}), \
                mock.patch.object(ex, "amend_order"), \
                mock.patch.object(ex, "cancel", return_value=True):
            self.assertTrue(self.verify())
        trade = self.trade()
        self.assertEqual(trade["status"], "pending")
        self.assertEqual(trade["entry_order_id"], "o1")


class FillTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(monitor.sc.ex, "instrument", return_value=INFO)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_full_fill_passes_check_3(self):
        short = monitor._check_filled(self.trade(), D("7.6"))
        self.assertIsNone(short)
        self.assertEqual(self.checks()[3]["result"], "pass")

    def test_short_fill_places_topup_without_new_exit_legs(self):
        short = monitor._check_filled(self.trade(), D("5.1"))
        self.assertEqual(short, D("2.5"))
        trade = {**self.trade(), "filled_qty": 5.1}
        with mock.patch.object(ex, "available_balance", return_value=D("1000")), \
                mock.patch.object(ex, "place_limit_entry", return_value="top1") as place:
            monitor._place_topup(trade, short)
        place.assert_called_once_with("XYZUSDT", "Buy", D("2.5"), ENTRY)
        self.assertEqual(self.trade()["topup_order_id"], "top1")
        self.assertEqual(self.checks()[3]["result"], "corrected")

    def test_shortfall_below_minimum_is_uncorrectable(self):
        info = dict(INFO, min_qty=D("3"))
        with mock.patch.object(monitor.sc.ex, "instrument", return_value=info):
            self.assertIsNone(monitor._check_filled(self.trade(), D("5.1")))
        self.assertEqual(self.checks()[3]["result"], "uncorrectable")

    def test_topup_without_margin_is_uncorrectable(self):
        trade = {**self.trade(), "filled_qty": 5.1}
        with mock.patch.object(ex, "available_balance", return_value=D("1")), \
                mock.patch.object(ex, "place_limit_entry") as place:
            monitor._place_topup(trade, D("2.5"))
        place.assert_not_called()
        self.assertEqual(self.checks()[3]["result"], "uncorrectable")
        self.assertIsNone(self.trade()["topup_order_id"])


class OpenTradeTests(Base):
    def setUp(self):
        super().setUp()
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 5.1, "qty": 5.1, "entry_price": 100.0,
            "tp_order_id": "tp1", "sl_order_id": "sl1",
            "topup_order_id": "top1", "topup_qty": 2.5,
        })

    def legs(self, qty):
        return {
            "tp1": {"qty": qty, "price": "101.30"},
            "sl1": {"qty": qty, "triggerPrice": "99.00"},
        }

    def test_filled_topup_amends_both_legs_to_new_total(self):
        state = mock.Mock(orders={}, exits_checked=set())
        state.open_orders.return_value = {}
        before, after = self.legs("5.1"), self.legs("7.6")
        with mock.patch.object(ex, "order_state", return_value={
                    "cumExecQty": "2.5", "avgPrice": "100", "orderStatus": "Filled"}), \
                mock.patch.object(ex, "open_orders", side_effect=[before, after]), \
                mock.patch.object(ex, "amend_order") as amend:
            self.assertTrue(monitor._settle_topup(self.trade(), state))
        self.assertEqual(amend.call_count, 2)
        amend.assert_any_call("XYZUSDT", "tp1", qty=D("7.6"), price=TP)
        amend.assert_any_call("XYZUSDT", "sl1", qty=D("7.6"), trigger_price=SL)
        trade = self.trade()
        self.assertAlmostEqual(trade["filled_qty"], 7.6)
        self.assertIsNone(trade["topup_order_id"])
        self.assertEqual(self.checks()[4]["result"], "corrected")
        self.assertFalse(db.has_check(self.trade_id, 5))

    def test_unfilled_dead_topup_is_cleared_and_recorded(self):
        state = mock.Mock(orders={}, exits_checked=set())
        state.open_orders.return_value = {}
        with mock.patch.object(ex, "order_state", return_value={
                "cumExecQty": "0", "orderStatus": "Cancelled"}):
            self.assertTrue(monitor._settle_topup(self.trade(), state))
        self.assertIsNone(self.trade()["topup_order_id"])
        self.assertEqual(self.checks()[3]["result"], "uncorrectable")

    def test_check_4_passes_and_detects_wrong_leg(self):
        state = mock.Mock(exits_checked=set())
        with mock.patch.object(ex, "open_orders", return_value=self.legs("5.1")):
            monitor._check_exits(self.trade(), D("5.1"), state)
        self.assertEqual(self.checks()[4]["result"], "pass")
        db.clear_check(self.trade_id, 4)
        with mock.patch.object(ex, "open_orders", side_effect=[
                    self.legs("5.1"), self.legs("7.6")]), \
                mock.patch.object(ex, "amend_order") as amend:
            monitor._check_exits(self.trade(), D("7.6"), state)
        self.assertEqual(amend.call_count, 2)
        self.assertEqual(self.checks()[4]["result"], "corrected")

    def test_check_5_flags_a_short_position(self):
        state = mock.Mock(positions={("XYZUSDT", "Buy"): {"size": "3.0"}})
        with mock.patch.object(ex, "open_orders", return_value=self.legs("5.1")):
            monitor._check_open(self.trade(), state)
        self.assertEqual(self.checks()[5]["result"], "fail")
        self.assertIn("smaller than the trade", self.checks()[5]["detail"])

    def test_latest_checks_keeps_newest_per_number(self):
        db.record_check(self.trade_id, 3, "filled", "uncorrectable")
        db.record_check(self.trade_id, 3, "filled", "corrected")
        latest = db.latest_checks([self.trade_id])[self.trade_id]
        self.assertEqual([(c["number"], c["result"]) for c in latest], [(3, "corrected")])


class PartialFillTests(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(monitor.sc.ex, "instrument", return_value=INFO)
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self, **overrides):
        state = mock.Mock()
        state.orders = {}
        state.exits_checked = set()
        state.counts = {"filled": 0, "repaired": 0, "updated": 0,
                        "closed": 0, "cancelled": 0, "imported": 0}
        state.positions = {}
        state.open_orders = mock.Mock(return_value={})
        for key, value in overrides.items():
            setattr(state, key, value)
        return state

    def legs(self, qty):
        return {
            "tp1": {"qty": qty, "price": "101.30"},
            "sl1": {"qty": qty, "triggerPrice": "99.00"},
        }

    def test_partial_entry_is_not_cancelled_and_exits_track_it(self):
        db.update_trade(self.trade_id, {"entry_order_id": "o1"})
        trade = self.trade()
        state = self.state()
        state.open_orders.return_value = {
            "o1": {"cumExecQty": "5.1", "avgPrice": "100", "qty": "7.6"}
        }
        with mock.patch.object(ex, "cancel") as cancel, \
                mock.patch.object(ex, "place_tp_limit", return_value="tp1") as tp, \
                mock.patch.object(ex, "place_sl_stop", return_value="sl1") as sl, \
                mock.patch.object(ex, "place_limit_entry") as extra_entry, \
                mock.patch.object(ex, "open_orders", return_value=self.legs("5.1")):
            monitor._handle_pending(trade, state)
        cancel.assert_not_called()
        extra_entry.assert_not_called()
        tp.assert_called_once_with("XYZUSDT", "Buy", D("5.1"), TP)
        sl.assert_called_once_with("XYZUSDT", "Buy", D("5.1"), SL)
        saved = self.trade()
        self.assertEqual(saved["status"], "open")
        self.assertAlmostEqual(saved["filled_qty"], 5.1)
        self.assertEqual(saved["entry_order_id"], "o1")
        self.assertEqual(self.checks()[3]["result"], "tracking")

    def test_later_fill_amends_exits_to_cumulative_quantity(self):
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 5.1, "qty": 5.1, "entry_price": 100.0,
            "entry_order_id": "o1", "tp_order_id": "tp1", "sl_order_id": "sl1",
        })
        state = self.state()
        state.positions = {("XYZUSDT", "Buy"): {"size": "7.6", "markPrice": "100"}}
        state.open_orders.return_value = {
            "o1": {"cumExecQty": "7.6", "avgPrice": "100"},
            **self.legs("5.1"),
        }
        with mock.patch.object(ex, "open_orders", side_effect=[self.legs("5.1"), self.legs("7.6")]), \
                mock.patch.object(ex, "amend_order") as amend:
            monitor._handle_open(self.trade(), state)
        self.assertEqual(amend.call_count, 2)
        amend.assert_any_call("XYZUSDT", "tp1", qty=D("7.6"), price=TP)
        amend.assert_any_call("XYZUSDT", "sl1", qty=D("7.6"), trigger_price=SL)
        saved = self.trade()
        self.assertAlmostEqual(saved["filled_qty"], 7.6)
        self.assertEqual(saved["entry_order_id"], "o1")

    def test_dead_partial_entry_tops_up_the_remainder(self):
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 5.1, "qty": 5.1, "entry_price": 100.0,
            "entry_order_id": "o1", "tp_order_id": "tp1", "sl_order_id": "sl1",
        })
        state = self.state()
        state.positions = {("XYZUSDT", "Buy"): {"size": "5.1", "markPrice": "100"}}
        state.open_orders.return_value = {
            "top2": {"cumExecQty": "0"}, **self.legs("5.1"),
        }
        with mock.patch.object(ex, "order_state", return_value={
                    "cumExecQty": "5.1", "avgPrice": "100", "orderStatus": "Cancelled"}), \
                mock.patch.object(ex, "open_orders", return_value=self.legs("5.1")), \
                mock.patch.object(ex, "available_balance", return_value=D("1000")), \
                mock.patch.object(ex, "place_limit_entry", return_value="top2") as place:
            monitor._handle_open(self.trade(), state)
        place.assert_called_once_with("XYZUSDT", "Buy", D("2.5"), ENTRY)
        saved = self.trade()
        self.assertIsNone(saved["entry_order_id"])
        self.assertEqual(saved["topup_order_id"], "top2")

    def test_partial_topup_is_followed_by_the_remaining_quantity(self):
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 5.1, "qty": 5.1, "entry_price": 100.0,
            "tp_order_id": "tp1", "sl_order_id": "sl1",
            "topup_order_id": "top1", "topup_qty": 2.5,
        })
        state = self.state()
        state.open_orders.return_value = {"top1": {"cumExecQty": "1.0", "avgPrice": "100"}}
        with mock.patch.object(ex, "open_orders", side_effect=[{}, self.legs("5.1"), self.legs("6.1")]), \
                mock.patch.object(ex, "order_state", return_value={
                    "cumExecQty": "1.0", "avgPrice": "100",
                    "orderStatus": "PartiallyFilledCanceled"}), \
                mock.patch.object(ex, "amend_order"), \
                mock.patch.object(ex, "cancel") as cancel, \
                mock.patch.object(ex, "available_balance", return_value=D("1000")), \
                mock.patch.object(ex, "place_limit_entry", return_value="top2") as place:
            self.assertTrue(monitor._settle_topup(self.trade(), state))
        cancel.assert_called_once_with("XYZUSDT", "top1")
        place.assert_called_once_with("XYZUSDT", "Buy", D("1.5"), ENTRY)
        saved = self.trade()
        self.assertEqual(saved["topup_order_id"], "top2")
        self.assertAlmostEqual(saved["filled_qty"], 6.1)

    def test_five_partial_fills_end_with_full_exit_quantity(self):
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 1.0, "qty": 1.0, "entry_price": 100.0,
            "entry_order_id": "o1", "tp_order_id": "tp1", "sl_order_id": "sl1",
        })
        state = self.state()
        state.positions = {("XYZUSDT", "Buy"): {"size": "7.6", "markPrice": "100"}}
        previous = 1.0
        for filled in (2.5, 4.0, 6.0, 7.6):
            state.open_orders.return_value = {
                "o1": {"cumExecQty": str(filled), "avgPrice": "100"},
                **self.legs(str(filled)),
            }
            with mock.patch.object(ex, "open_orders", side_effect=[
                        self.legs(str(previous)), self.legs(str(filled))]), \
                    mock.patch.object(ex, "amend_order") as amend:
                monitor._handle_open(self.trade(), state)
            amend.assert_any_call("XYZUSDT", "tp1", qty=D(str(filled)), price=TP)
            amend.assert_any_call("XYZUSDT", "sl1", qty=D(str(filled)), trigger_price=SL)
            previous = filled
        self.assertAlmostEqual(self.trade()["filled_qty"], 7.6)

    def test_fresh_fill_survives_stale_position_snapshot(self):
        db.update_trade(self.trade_id, {
            "status": "open", "filled_qty": 5.1, "qty": 5.1, "entry_price": 100.0,
            "entry_order_id": "o1", "tp_order_id": "tp1", "sl_order_id": "sl1",
        })
        state = self.state()
        state.positions = {}
        state.open_orders.return_value = {
            "o1": {"cumExecQty": "5.1", "avgPrice": "100"}, **self.legs("5.1"),
        }
        fresh = {("XYZUSDT", "Buy"): {"size": "5.1", "markPrice": "100"}}
        with mock.patch.object(ex, "positions", return_value=fresh), \
                mock.patch.object(ex, "open_orders", return_value=self.legs("5.1")), \
                mock.patch.object(ex, "cancel") as cancel:
            monitor._handle_open(self.trade(), state)
        cancel.assert_not_called()
        self.assertEqual(self.trade()["status"], "open")

    def test_close_cancels_a_still_working_entry(self):
        db.update_trade(self.trade_id, {
            "status": "open", "entry_order_id": "o1", "filled_qty": 5.1, "qty": 5.1,
        })
        state = self.state()
        with mock.patch.object(ex, "cancel") as cancel, \
                mock.patch.object(ex, "open_orders", return_value={}):
            monitor._close(self.trade(), "test", state)
        cancel.assert_any_call("XYZUSDT", "o1")
        self.assertIsNone(self.trade()["entry_order_id"])


if __name__ == "__main__":
    unittest.main()
