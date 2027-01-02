import unittest
from unittest.mock import Mock

import sp_booking_plugin as booking
import test_mirror_wait as mirror
from test_work_extension import at


class ScheduledArrivalTest(unittest.TestCase):
    post = mirror.MirrorWaitTest.post

    def setUp(self):
        mirror.MirrorWaitTest.setUp(self)
        self.sender = Mock()
        self.sender.send.return_value = 500
        self.boards = booking._LiveAvailabilityBoards(self.db, self.sender, mirror.fixture.OWNER, "test")

    def appointment(self, code="299"):
        menu = f"{code}\n6.15pm\n280/380/560\ncus maybe will pay sgd"
        sp = self.post(None, 15, menu, at(17,55))
        room = self.post(code, 101, menu, at(17,56))
        self.post(None, 16, "reach bro", at(18,14), reply_to_message=sp)
        return room

    def test_cancel_then_arrive_then_prompt_then_release(self):
        offer = self.post("299", 90, "750 6h3s mirror R", at(17,35))
        self.assertIn("299",self.db.mirror_waiting_codes(at(17,36)))
        self.post("299", 94, "Cc", at(17,39), sender=mirror.WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(17,40)))
        room = self.appointment()
        self.post("299", 108, "R", at(18,15), reply_to_message=room)
        self.post("299", 109, "Cc", at(18,16), reply_to_message=offer)
        self.assertEqual(len(self.db.upcoming("299",at(17))),1)
        self.assertFalse(self.db.mirror_waiting_codes(at(18,18)))
        for cmd in ["/now", "/list 299"]:
            self.post(None,200,cmd,at(18,19),sender={"id":mirror.fixture.OWNER})
            self.assertIn("顾客已到，等待签到", self.wire.call_args.args[1]["text"])
        self.boards.ask_waiting_rooms(at(18,29,59))
        self.sender.send.assert_not_called()
        self.assertEqual(self.db.release_no_shows(at(18,30)),0)
        booking.datetime.now.return_value=at(18,30)
        self.boards.ask_waiting_rooms(at(18,30))
        self.assertEqual(self.sender.send.call_args.args[0],mirror.ROOMS["299"])
        self.boards.ask_waiting_rooms(at(18,30,10))
        self.sender.send.assert_called_once()
        self.assertEqual(self.db.release_no_shows(at(18,44,59)),0)
        self.assertEqual(self.db.release_no_shows(at(18,45)),1)

    def test_another_worker_wait_and_checkin_keep_original_duration(self):
        self.appointment("263")
        self.post("263",110,"wait",at(18,28))
        self.boards.ask_waiting_rooms(at(18,30))
        self.sender.send.assert_not_called()
        self.post("263",111,"In1/380",at(18,35),sender=mirror.WORKER)
        self.boards.ask_waiting_rooms(at(18,50))
        self.sender.send.assert_not_called()
        row, = self.db.upcoming("263",at(18))
        self.assertEqual((row.start,row.end,row.amount),(at(18,35),at(19,35),"380"))

    def test_passive_topic_arrival_matches_exact_room_original(self):
        chat = {"id":-876543,"type":"supergroup","is_forum":True}
        fields = dict(chat=chat,is_topic_message=True,message_thread_id=2)
        with self.db._write() as db:
            db.execute("INSERT INTO ovn_source_topics(chat,topic) VALUES(?,?)",(chat["id"],2))
        menu = "283\n6.15pm\n280/380/560"
        sp = self.post(None, 21, menu, at(17,55), **fields)
        self.post("283",101,menu,at(17,56))
        self.post(None, 23,"reach bro",at(18,14),reply_to_message=sp,**fields)
        row, = self.db._db.execute("SELECT * FROM booking_waits")
        self.assertEqual((row["arrived"],row["chat"],row["mid"]),(1, mirror.ROOMS["283"],101))
