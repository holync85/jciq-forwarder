import unittest
from datetime import datetime, timedelta

import sp_booking_plugin as booking


class TestSingleWorkerOvernightPrice(unittest.TestCase):
    def setUp(self):
        self.ledger = booking.Ledger(":memory:")
        self.addCleanup(self.ledger.close)
        self.room = {"id": -251, "type": "supergroup"}
        self.ledger.set_route("251", self.room["id"])
        self.start = datetime(2026, 12, 31, 22, tzinfo=booking.MYT)
        self.arrival = self.start - timedelta(minutes=8)
        self.bot = booking.BookingBot(self.ledger, booking._PreparedBookingUpdate(),
                                      42, "testbot", clock=lambda: self.arrival)
        order = booking.WorkOvernight("251", "desk", self.start, 720, "OVN 12h", 1000, 100)
        self.ledger.record_work_overnight(self.room["id"], 10, order)
        self.bid = self.ledger.upcoming("251", self.arrival)[0].id

    def report(self, text, mid, instant):
        self.bot.observe_work_order({"chat": self.room, "from": {"id": 17}, "text": text,
                                     "message_id": mid, "date": int(instant.timestamp())})

    def assert_checked_in(self, price):
        self.report(f"In2.3.4.5/{price}", 11, self.arrival)
        self.report(f"In2.3.4.5/{price}", 11, self.arrival)
        self.ledger.release_no_shows(self.start + timedelta(minutes=16))
        active = self.ledger.upcoming("251", self.start)
        self.assertEqual([b.id for b in active], [self.bid])
        self.assertEqual(active[0].end, self.arrival + timedelta(hours=12))
        self.assertEqual(active[0].amount, "1100")
        finish = self.start + timedelta(hours=1)
        self.report("Out2.3.4.5", 12, finish)
        self.assertEqual(self.ledger.get(self.bid).end, finish)

    def test_base_price_without_driver_receipt(self):
        self.assert_checked_in(1000)

    def test_total_price_without_driver_receipt(self):
        self.assert_checked_in(1100)

    def test_other_price_does_not_confirm_booking(self):
        self.report("In2.3.4.5/300", 11, self.arrival)
        self.ledger.release_no_shows(self.start + timedelta(minutes=16))
        self.assertEqual(self.ledger.get(self.bid).state, "cancelled")
