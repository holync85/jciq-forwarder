from datetime import datetime, timedelta
import unittest

import sp_booking_plugin as booking


class CancelledRoomArrivalTest(unittest.TestCase):
    def setUp(self):
        self.db = booking.Ledger(":memory:")
        self.addCleanup(self.db.close)
        self.start = datetime(2027, 1, 1, 1, 15, tzinfo=booking.MYT)
        self.now = self.start
        self.room = {"id": -1234, "type": "supergroup"}
        self.db.set_route("275", self.room["id"])
        self.db.import_duty(booking.duty_day(self.start), ["275"], 10, 1, 10)
        self.bot = booking.BookingBot(self.db, booking._PreparedBookingUpdate(), 81, "testbot", clock=lambda: self.now)
        self.order = self.post(1, "275 115am 240", -13)
        self.item, = self.db.upcoming("275", self.start)
        self.post(2, "Cc", 12, self.order)

    def post(self, mid, text, delta, reply=None, sender=100):
        self.now = self.start + timedelta(minutes=delta)
        msg = {"chat": self.room, "from": {"id": sender}, "text": text, "message_id": mid,
               "date": int(self.now.timestamp())}
        if reply:
            msg["reply_to_message"] = reply
        self.bot.observe_work_order(msg)
        return msg

    def test_room_reply_holds_until_actual_checkin(self):
        self.assertEqual(self.db.get(self.item.id).state, "cancelled")
        self.post(3, "R", 26, self.order)
        self.assertEqual(self.db.get(self.item.id).state, "sent")
        self.assertNotIn("275", self.db.available_codes(self.now, 60))
        self.assertIn("有单，待签到", self.bot.board_pages(self.order, "now", "")[0])
        self.post(4, "2in240", 32, sender=200)
        self.assertEqual(self.db.get(self.item.id).end, self.now + timedelta(hours=1))
        self.assertFalse(self.db.waiting_room_arrivals(self.now))

    def test_cancel_replay_and_no_show(self):
        self.post(3, "R", 26, self.order)
        self.post(4, "Cc", 27, self.order)
        self.post(3, "R", 26, self.order)
        self.assertEqual(self.db.get(self.item.id).state, "cancelled")
        self.post(5, "R", 28, self.order)
        self.assertEqual(self.db.release_no_shows(self.now + timedelta(minutes=14)), 0)
        self.assertEqual(self.db.release_no_shows(self.now + timedelta(minutes=15)), 1)
        self.post(5, "R", 28, self.order)
        self.assertEqual(self.db.get(self.item.id).state, "cancelled")

    def test_worker_cc_after_room_arrival(self):
        self.db.numeric_checkin_scopes = {("275", self.room["id"], 200)}
        self.post(3, "R", 26, self.order)
        self.post(4, "Cc", 30, sender=345)
        self.assertEqual(self.db.get(self.item.id).state, "sent")
        self.post(5, "Cc", 37, sender=200)
        self.assertEqual(self.db.get(self.item.id).state, "cancelled")
        self.assertIn("275", self.db.available_codes(self.now, 60))

    def test_question_and_unquoted_r_do_not_restore(self):
        self.post(3, "in sis?", 26, self.order)
        self.post(4, "R", 27)
        self.assertEqual(self.db.get(self.item.id).state, "cancelled")
