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
