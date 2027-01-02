import unittest

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class EarlyBookingTest(unittest.TestCase):
    setUp = fixture.MirrorWaitTest.setUp
    post = fixture.MirrorWaitTest.post

    def book(self, source="222"):
        self.post("222", 10, "Working 2 pm ka", at(11), sender=fixture.WORKER)
        return self.post(source, 15, "222 1.15pm 250 1h", at(13))

    def ask(self):
        board = booking._LiveAvailabilityBoards(self.db, self.bot.tg, fixture.fixture.OWNER, "test")
        self.wire.return_value = {"message_id": 20}
        board.ask_pending_delays(at(13, 1))
        question = self.wire.call_args.args[1]
        self.assertEqual(question["chat_id"], fixture.ROOMS["222"])
        self.assertIn("1:15pm 预约待确认", question["text"])
        self.wire.reset_mock()
        board.ask_pending_delays(at(13, 2))
        self.wire.assert_not_called()
        return {"chat": {"id": question["chat_id"]}, "message_id": 20}

    def free(self, hour, minute=0):
        return "222" in self.db.available_codes(at(hour, minute), 1)

    def test_timeout_updates_availability_and_list(self):
        self.book()
        self.ask()
        self.assertFalse(self.free(13))
        self.assertEqual(self.db.release_no_shows(at(13, 29, 59)), 0)
        self.assertEqual(self.db.release_no_shows(at(13, 30)), 1)
        self.assertTrue(self.free(13, 30))
        self.post(None, 1002, "/now", at(13,30), sender={"id": fixture.fixture.OWNER})
        board = self.wire.call_args.args[1]["text"]
        self.assertNotIn("提前预约待确认", board)
        self.assertIn("222", board)
        self.assertNotIn("222👉", board)
        self.assertEqual(self.db.release_no_shows(at(13, 31)), 0)
        self.assertTrue(any(kind=="free" and start==int(at(13,30).timestamp())
                            for kind,start,end in self.db.worker_schedule("222", fixture.fixture.DAY).slots))

    def test_confirmation_actual_checkin_and_checkout(self):
        self.book()
        reply = self.ask()
        self.post("222", 21, "可以", at(13, 2), sender=fixture.WORKER, reply_to_message=reply)
        self.post("222", 22, "In1/250", at(13, 17), sender=fixture.WORKER)
        self.assertEqual(self.db.release_no_shows(at(13, 30)), 0)
        self.assertFalse(self.free(14, 16))
        self.assertTrue(self.free(14, 17))
        self.post("222", 24, "Out 1", at(13, 45), sender=fixture.WORKER)
        self.assertTrue(self.free(13, 45))

    def test_new_opening_and_explicit_refusal(self):
        self.book()
        prompt = self.ask()
        self.post("222", 21, "接完这单，2pm 才开工", at(13, 5), sender=fixture.WORKER)
        self.assertEqual(self.db.release_no_shows(at(13, 30)), 1)
        self.assertFalse(self.free(13, 30))
        self.assertTrue(self.free(14))
        self.post("222", 22, "222 1.45pm 250 1h", at(13, 32))
        self.post("222", 23, "不能接", at(13, 33), sender=fixture.WORKER,
                  reply_to_message={"chat": prompt["chat"], "message_id": 22})
        self.assertEqual(self.db.release_no_shows(at(14)), 0)

    def test_sp_order_questions_go_to_room_and_wait_is_preserved(self):
        self.book(None)
        prompt = self.ask()
        self.post("222", 21, "继续等", at(13, 22), sender=fixture.WORKER, reply_to_message=prompt)
        self.assertEqual(self.db.release_no_shows(at(13, 30)), 0)
        self.post("222", 22, "In1/250", at(13, 36), sender=fixture.WORKER)
        self.assertFalse(self.free(14, 35))
        self.assertTrue(self.free(14, 36))

    def test_retime_replaces_pending_time_and_grace(self):
        order = self.book()
        self.ask()
        self.post("222", 24, "改到 1.40pm", at(13, 6), reply_to_message=order)
        q = self.db._db.execute("SELECT * FROM early_bookings").fetchone()
        self.assertEqual(q["scheduled"], int(at(13,40).timestamp()))
        self.assertIsNone(q["prompt"])
        self.assertEqual(self.db.release_no_shows(at(13,30)), 0)
        self.assertEqual(self.db.release_no_shows(at(13,55)), 1)
        self.assertTrue(self.free(13,55))

    def test_real_now_board_and_new_opening_after_acceptance(self):
        self.book()
        self.post(None, 1000, "/now", at(13,1), sender={"id": fixture.fixture.OWNER})
        self.assertIn("提前预约待确认", self.wire.call_args.args[1]["text"])
        prompt = self.ask()
        self.post("222", 21, "可以，接完这单2pm才开工", at(13,4),
                  sender=fixture.WORKER, reply_to_message=prompt)
        self.assertEqual(self.db._db.execute("SELECT status FROM early_bookings").fetchone()[0], "accepted")
        self.assertEqual(self.db.release_no_shows(at(13,30)), 1)
        self.assertFalse(self.free(13,30))
        self.assertTrue(self.free(14))

    def test_wait_beyond_original_end_preserves_actual_duration(self):
        self.book()
        prompt = self.ask()
        self.post("222", 21, "还在等", at(13,22), sender=fixture.WORKER, reply_to_message=prompt)
        self.assertEqual(self.db.release_no_shows(at(14,20)), 0)
        self.assertFalse(self.free(14,20))
        self.post("222", 22, "in1/250", at(14,21), sender=fixture.WORKER)
        self.assertFalse(self.free(15,20))
        self.assertTrue(self.free(15,21))

    def test_existing_order_recovers_without_repeating_the_question(self):
        self.book()
        with self.db._write() as db:
            db.execute("DELETE FROM early_bookings")
        self.db.restore_early_bookings(at(13,1))
        self.ask()
        self.db.restore_early_bookings(at(13,4))
        self.assertEqual(self.db.release_no_shows(at(13,30)), 1)
        self.assertTrue(self.free(13,30))

    def test_customer_not_here_keep_waiting_then_check_in_at_140(self):
        self.book()
        self.ask()
        self.post("222", 35, "顾客还没到，继续等", at(13,25), sender=fixture.WORKER)
        self.post(None, 1001, "/now", at(13,30), sender={"id": fixture.fixture.OWNER})
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"], 15).state, "sent")
        self.assertFalse(self.free(13,30))
        self.post("222", 38, "in1/250", at(13,40), sender=fixture.WORKER)
        self.post(None, 1002, "/now", at(13,40), sender={"id": fixture.fixture.OWNER})
        self.assertIn("222👉2:40pm", self.wire.call_args.args[1]["text"])
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"], 15).end, at(14,40))
