import unittest
from datetime import datetime, timedelta

import sp_booking_plugin as booking


class ArrivalOvernightTest(unittest.TestCase):
    order = "11pm reach 8hour 3shot\n268-780\nDriver-70\nTotal : 850\n\nSunrise Tower"

    def setUp(self):
        self.db = booking.Ledger(":memory:")
        self.addCleanup(self.db.close)
        self.room = {"id": -268, "type": "supergroup"}
        self.db.set_route("268", self.room["id"])
        self.day = datetime(2026, 12, 31, tzinfo=booking.MYT)
        self.bot = booking.BookingBot(self.db, booking._PreparedBookingUpdate(), 42, "testbot",
                                      clock=lambda: self.day + timedelta(hours=23, minutes=20))

    def post(self, mid, when, text, reply=None, sender=42):
        message = {"chat": self.room, "message_id": mid, "from": {"id": sender},
                   "date": int(when.timestamp()), "text": text}
        if reply:
            message["reply_to_message"] = reply
        self.bot.observe_work_order(message)
        return message

    def test_revised_room_order_and_two_checkin_reports(self):
        original = self.post(10, self.day.replace(hour=18), "268 11pm 8h ic ovn 750")
        bid = self.db.upcoming("268", self.day)[0].id
        updated = self.post(11, self.day.replace(hour=20), self.order, original)
        arrival = self.day.replace(hour=23, minute=14)
        self.post(12, arrival, "In3.5/780", sender=88)
        receipt = "31/12\n268 in\n780+70\nCash 850 ✅"
        self.post(13, arrival + timedelta(seconds=30), receipt, updated, sender=99)
        self.post(13, arrival + timedelta(seconds=30), receipt, updated, sender=99)
        self.db.release_no_shows(self.day.replace(hour=23, minute=17))
        row, = self.db.upcoming("268", self.day)
        self.assertEqual((row.id, row.start, row.end, row.amount),
                         (bid, arrival, arrival + timedelta(hours=8), "850"))
        order, = self.db.overnight_orders(self.day.date())
        self.assertEqual((order.base, order.supplement, order.total), (780, 70, 850))
        self.assertEqual(order.service, "Outcall OVN 8H 3S；Sunrise Tower")
        self.assertEqual(self.db._db.execute("SELECT mid FROM booking_attendance WHERE booking_id=?",
                                              (bid,)).fetchone()[0], 13)

    def test_standalone_itemized_booking_and_invalid_totals(self):
        posted = self.day.replace(hour=20)
        for text in (self.order.replace("850", "800"), self.order.replace("11pm", "11am"),
                     self.order.replace("8hour", "1hour"), self.order + "?"):
            self.assertIsNone(booking.parse_compact_overnight(text, posted))
        self.post(10, posted, self.order)
        row, = self.db.upcoming("268", self.day)
        self.assertEqual(row.end - row.start, timedelta(hours=8))
