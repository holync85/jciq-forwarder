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
        self.assertEqual(question["text"], "222 · Can you start early for the 1:15pm booking?")
        self.wire.reset_mock()
        board.ask_pending_delays(at(13, 2))
        self.wire.assert_not_called()
        return {"chat": {"id": question["chat_id"]}, "message_id": 20}

    def free(self, hour, minute=0):
        return "222" in self.db.available_codes(at(hour, minute), 1)

    def test_queued_question_from_an_older_release_is_sent_in_english(self):
        self.book()
        with self.db._write() as db:
            db.execute("UPDATE early_bookings SET question = '请问可以提早接吗？'")
        self.ask()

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

    def wait_deadline(self):
        return self.db._db.execute("SELECT follow_up FROM booking_waits").fetchone()[0]

    def test_customer_not_here_alone_extends_then_real_checkin(self):
        self.book()
        self.post("222", 35, "顾客还没到", at(13,25), sender=fixture.WORKER)
        self.assertEqual(self.wait_deadline(),int(at(13,40).timestamp()))
        self.post(None, 1001, "/now", at(13,30), sender={"id": fixture.fixture.OWNER})
        board = self.wire.call_args.args[1]["text"]
        self.assertIn("顾客未到，继续等",board)
        self.assertIn("222👉跟进 1:40pm",board)
        self.post("222", 38, "in1/250", at(13,40), sender=fixture.WORKER)
        self.post(None, 1002, "/now", at(13,40), sender={"id": fixture.fixture.OWNER})
        self.assertIn("222👉2:40pm", self.wire.call_args.args[1]["text"])
        self.assertEqual(self.db._db.execute("SELECT count(*) FROM booking_waits").fetchone()[0],0)

    def test_each_wait_renews_once_and_only_cc_releases(self):
        self.book()
        self.post("222", 35, "Wait", at(13,25), sender=fixture.WORKER)
        again = self.post("222", 38, "继续等待", at(13,38), sender=fixture.WORKER)
        self.bot.handle(again)
        self.assertEqual(self.wait_deadline(),int(at(13,53).timestamp()))
        self.assertEqual(self.db.release_no_shows(at(13,55)),0)
        self.assertFalse(self.free(13,55))
        self.post("222", 39, "cc", at(13,56), sender=fixture.WORKER)
        self.assertTrue(self.free(13,56))
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"],15).state,"cancelled")

    def test_regular_booking_wait_past_midnight_and_cancel(self):
        self.post("222", 19, "222 11.30pm 250 1h", at(23))
        self.post("222", 22, "客人还没来", at(23,40), sender=fixture.WORKER)
        self.assertEqual(self.db.release_no_shows(at(36)),0)
        self.assertFalse(self.free(36))
        self.post("222", 25, "取消", at(36), sender=fixture.WORKER)
        self.assertTrue(self.free(36))
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"],19).state,"cancelled")

    def test_non_wait_cancel_questions_and_wrong_room(self):
        self.book()
        self.post("263", 20, "wait", at(13,24), sender=fixture.WORKER)
        self.post("222", 21, "顾客还没到吗？", at(13,24), sender=fixture.WORKER)
        self.post("222", 22, "不要等", at(13,24), sender=fixture.WORKER)
        self.assertIsNone(self.db._db.execute("SELECT 1 FROM booking_waits").fetchone())
        self.post("222", 23, "WAIT", at(13,25), sender=fixture.WORKER)
        self.post("222", 24, "不要取消", at(13,26), sender=fixture.WORKER)
        self.post("222", 25, "cc?", at(13,27), sender=fixture.WORKER)
        self.assertEqual(self.db.release_no_shows(at(13,40)),0)
        self.assertFalse(self.free(13,40))

    def test_quoted_checkin_after_original_end_uses_waited_booking(self):
        self.book()
        wait = self.post("222", 35, "wait", at(13,25), sender=fixture.WORKER)
        self.post("222", 36, "in1/250", at(14,30), sender=fixture.WORKER, reply_to_message=wait)
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"],15).end,at(15,30))
        self.assertTrue(self.free(15,30))

    def start_followup(self):
        self.book()
        self.post("222", 35, "顾客还没到", at(13,25), sender=fixture.WORKER)
        self.wire.reset_mock()
        return booking._LiveAvailabilityBoards(self.db,self.bot.tg,fixture.fixture.OWNER,"test")

    def send_followup(self, boards, when, mid):
        booking.datetime.now.return_value = when
        self.wire.return_value = {"message_id": mid}
        boards.ask_pending_delays(when)
        payload = self.wire.call_args.args[1]
        self.assertEqual((payload["chat_id"],payload["text"]), (fixture.ROOMS["222"],booking.WAIT_QUESTION))
        return {"chat":{"id":fixture.ROOMS["222"]},"message_id":mid,"text":booking.WAIT_QUESTION,
                "from":{"id":987654,"is_bot":True}}

    def test_followup_silence_releases_at_delivered_deadline(self):
        boards = self.start_followup()
        boards.ask_pending_delays(at(13,39,59))
        self.wire.assert_not_called()
        self.send_followup(boards,at(13,40),45)
        self.assertEqual(self.wire.call_args.args[1]["reply_parameters"]["message_id"],35)
        self.wire.reset_mock()
        boards.ask_pending_delays(at(13,54))
        self.wire.assert_not_called()
        self.assertEqual(self.db.release_no_shows(at(13,54,59)),0)
        self.assertFalse(self.free(13,54))
        self.assertEqual(self.db.release_no_shows(at(13,55)),1)
        self.assertTrue(self.free(13,55))
        self.assertEqual(self.db.release_no_shows(at(13,56)),0)

    def test_wait_reply_resets_question_and_release_windows(self):
        boards = self.start_followup()
        prompt = self.send_followup(boards,at(13,40),45)
        self.post("222", 48, "wait", at(13,45), sender=fixture.WORKER,reply_to_message=prompt)
        self.assertEqual(self.db.release_no_shows(at(13,55)),0)
        self.wire.reset_mock()
        boards.ask_pending_delays(at(13,59,59))
        self.wire.assert_not_called()
        new_prompt = self.send_followup(boards,at(14),55)
        self.assertEqual(self.wire.call_args.args[1]["reply_parameters"]["message_id"],48)
        self.post("222", 56, "in", at(14,4),sender=fixture.WORKER,reply_to_message=new_prompt)
        self.assertEqual(self.db.lookup(fixture.ROOMS["222"],15).end,at(15,4))
        self.assertEqual(self.db.release_no_shows(at(14,16)),0)
        self.assertFalse(self.free(15,3))
        self.assertTrue(self.free(15,4))

    def test_replied_cancel_stops_prompt_cycle(self):
        boards = self.start_followup()
        prompt = self.send_followup(boards,at(13,40),45)
        self.post("222", 46, "取消", at(13,42), sender=fixture.WORKER,reply_to_message=prompt)
        self.assertTrue(self.free(13,42))
        self.wire.reset_mock()
        boards.ask_pending_delays(at(13,56))
        self.wire.assert_not_called()

    def test_undelivered_question_has_no_release_deadline(self):
        boards = self.start_followup()
        self.wire.side_effect = booking.SendUncertain("test delivery")
        boards.ask_pending_delays(at(13,40))
        self.assertEqual(self.db.release_no_shows(at(13,58)),0)
        self.wire.side_effect = None
        self.send_followup(boards,at(14),51)
        self.assertEqual(self.db.release_no_shows(at(14,14,59)),0)
        self.assertEqual(self.db.release_no_shows(at(14,15)),1)

    def test_wait_renewed_in_flight_is_not_expired_by_old_prompt(self):
        boards = self.start_followup()
        def renew(method, payload):
            self.db.room_wait_update({"from":fixture.WORKER,"chat":{"id":fixture.ROOMS["222"],"type":"supergroup"},
                                      "message_id":46,"date":int(at(13,41).timestamp())}, "wait")
            return {"message_id":45}
        self.wire.side_effect = renew
        boards.ask_pending_delays(at(13,40))
        self.assertEqual(self.db.release_no_shows(at(13,55)),0)
        self.assertIsNone(self.db._db.execute("SELECT prompt_mid FROM booking_waits").fetchone()[0])
        self.wire.side_effect = None
        self.send_followup(boards,at(13,56),52)
        self.assertEqual(self.db.release_no_shows(at(14,11)),1)
