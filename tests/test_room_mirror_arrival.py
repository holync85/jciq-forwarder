import unittest

import test_mirror_wait as mirror
from test_mirror_wait import SOURCE, WORKER, fixture
from test_work_extension import at


class RoomMirrorArrivalTest(unittest.TestCase):
    post = mirror.MirrorWaitTest.post
    lists = mirror.MirrorWaitTest.lists

    def setUp(self):
        mirror.MirrorWaitTest.setUp(self)
        self.chat = {"id": -1009000268, "type": "supergroup", "title": "🇹🇭268-VAVA❤️R203"}
        self.db.set_route("268", self.chat["id"])
        self.db.import_duty(fixture.DAY, ["268"], 200, 1, 200,
                            windows={"268": (at(11), at(27))}, overnight={"268": ("🇹🇭", True)})

    def room(self, mid, text, when, sender=SOURCE, **extra):
        return self.post("268", mid, text, when, chat=self.chat, sender=sender, **extra)

    def schedule(self, when):
        self.post(None, 1000, "/list 268", when, sender={"id": fixture.OWNER})
        return self.wire.call_args.args[1]["text"]

    def screenshot_sequence(self):
        self.room(10, "客人到mirror 240 room", at(16,56))
        self.room(11, "R", at(16,57))
        self.room(12, "@", at(16,57,10))
        self.room(13, "VaVa", at(16,57,20))
        self.room(14, "268 10pm 230", at(16,58))

    def test_last_related_activity_sets_both_boards_deadline(self):
        self.screenshot_sequence()
        self.assertEqual(self.lists(at(17))[1], {"268"})
        self.assertNotIn("268", self.lists(at(17))[0])
        schedule = self.schedule(at(17))
        self.assertIn("Mirror 等待", schedule)
        self.assertIn("10pm-11pm  booking", schedule)
        self.assertIn("5.12.20pm-10pm  free", schedule)
        self.assertEqual(self.lists(at(17,12,19))[1], {"268"})
        self.assertIn("268", self.lists(at(17,12,20))[0])
        self.assertNotIn("Mirror", self.schedule(at(17,12,20)))

    def test_bare_cc_only_releases_current_arrival(self):
        self.screenshot_sequence()
        cancel = self.room(15, "cc", at(17,1))
        self.bot.handle(cancel)
        self.assertNotIn("Mirror", self.schedule(at(17,1)))
        self.assertIn("10pm-11pm  booking", self.schedule(at(17,1)))
        self.assertIn("268", self.lists(at(17,1))[0])

    def test_checkin_starts_at_actual_time_and_survives_old_timeout(self):
        self.screenshot_sequence()
        self.room(15, "In1/240", at(17,2), WORKER)
        rows = self.db.upcoming("268", at(16))
        self.assertEqual([(r.start,r.end) for r in rows], [(at(17,2),at(18,2)),(at(22),at(23))])
        self.assertFalse(self.db.mirror_waiting_codes(at(17,2)))
        self.lists(at(17,13))
        self.assertIn("268👉6:02pm", self.wire.call_args.args[1]["text"])

    def test_wait_extends_only_while_live(self):
        self.room(10, "客人到了 Mirror 240 room", at(16,56))
        self.room(11, "客人还在等", at(17,10))
        self.room(12, "Thanks", at(17,19))
        self.assertEqual(self.db.mirror_waiting_codes(at(17,24,59)), {"268"})
        self.room(13, "wait", at(17,25))
        self.assertFalse(self.db.mirror_waiting_codes(at(17,25)))

    def test_question_and_miscellaneous_room_text_do_not_open_mirror(self):
        for mid, text in enumerate(("客人到mirror 240 room?", "clean the room", "268 10pm 230"), 10):
            self.room(mid, text, at(16,56))
        self.assertFalse(self.db.mirror_waiting_codes(at(17)))

    def test_all_requested_arrival_words_open_mirror_without_starting_work(self):
        for i, cue in enumerate(("r", "sampai", "Reach", "到了", "Room", "Room lai", "dah sampai", "客人到了")):
            with self.subTest(cue=cue):
                self.room(20 + 2*i, cue, at(17,i))
                self.assertEqual(self.db.mirror_waiting_codes(at(17,i)), {"268"})
                self.assertFalse(self.db.upcoming("268", at(16)))
                self.room(21 + 2*i, "cc", at(17,i,30))
                self.assertFalse(self.db.mirror_waiting_codes(at(17,i,30)))

    def test_900_tag_and_room_card_share_one_wait(self):
        chat = {"id": -1009000900, "type": "supergroup", "title": "🇹🇭900-FAY❤️R207"}
        self.db.set_route("900",chat["id"])
        self.db.import_duty(fixture.DAY, ["900"], 201, 1, 201, windows={"900":(at(11),at(27))},
                            overnight={"900":("🇹🇭",True)})
        def post(mid,text,when,**extra):
            return self.post("900",mid,text,when,chat=chat,**extra)
        post(10,"R Thanvarat",at(16,17),entities=[
            {"type":"text_mention","offset":2,"length":9,"user":{"id":99}}])
        self.assertEqual(self.lists(at(16,17))[1], {"900"})
        card = post(11,"XX\n900\nRm250\n1s\n\nRoom lai",at(16,17,34))
        self.bot.handle(card)
        post(12,"🇬🇧 English ➡ Thai:\nRoom lai",at(16,23),sender={"id":3,"is_bot":True})
        self.post(None,1000,"/list 900",at(16,24),sender={"id":fixture.OWNER})
        self.assertIn("4.32.34pm-3am  free",self.wire.call_args.args[1]["text"])
        self.assertFalse(self.db.upcoming("900",at(16)))
        self.assertEqual(self.db._db.execute("SELECT count(*) FROM mirror_offers").fetchone()[0],1)
        post(13,"In1/250",at(16,26),sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(16,26)))
        row, = self.db.upcoming("900",at(16))
        self.assertEqual((row.start,row.end,row.amount),(at(16,26),at(17,26),"250"))

    def test_active_booking_known_reply_and_current_work_take_precedence(self):
        current = self.room(10,"268 5pm 230",at(16))
        self.room(11,"Reach",at(16,20),reply_to_message=current)
        self.assertFalse(self.db.mirror_waiting_codes(at(16,20)))
        self.room(12,"sampai",at(16,58))
        self.room(13,"room",at(17,1))
        self.assertFalse(self.db.mirror_waiting_codes(at(17,1)))
        self.room(14,"In1/230",at(17,2),WORKER)
        self.room(15,"到了",at(17,4))
        self.assertFalse(self.db.mirror_waiting_codes(at(17,4)))

    def test_future_booking_does_not_block_an_unrelated_arrival(self):
        self.room(10,"268 10pm 230",at(16))
        self.room(11,"Room",at(17))
        self.assertEqual(self.lists(at(17))[1], {"268"})
        self.assertIn("10pm-11pm  booking",self.schedule(at(17)))
        self.assertFalse(self.db.mirror_waiting_codes(at(17,15)))

    def test_chatter_wrong_room_and_bot_do_not_establish_arrival(self):
        for mid,body in enumerate(("Room number?", "clean the room", "belum sampai", "还没到了",
                                   "Reach?", "XX\n900\nRm250\n1s\nRoom lai"),10):
            self.room(mid,body,at(17))
        self.room(21,"到了",at(17),sender={"id":3,"is_bot":True})
        self.assertFalse(self.db.mirror_waiting_codes(at(17)))

    def test_checkin_amount_is_taken_from_confirmed_visit(self):
        self.room(10,"XX\n268\nRm250\n1s\nRoom lai",at(16))
        self.room(11,"In1/260",at(16,5),WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(16,5)))
        row, = self.db.upcoming("268",at(16))
        self.assertEqual(row.amount,"260")

    def test_quoted_card_cancels_the_same_wait_and_replay_does_not_reopen(self):
        self.room(10,"R",at(16))
        card = self.room(11,"XX\n268\nRm250\n1s\nRoom lai",at(16,1))
        self.room(12,"cc",at(16,3),reply_to_message=card)
        self.bot.handle(card)
        self.assertFalse(self.db.mirror_waiting_codes(at(16,4)))
