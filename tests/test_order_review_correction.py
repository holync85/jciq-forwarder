import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_work_extension import at


ROOM = -1001234567950
TOPIC = 15
ORDER = "950 11.30pm 250"


class ReviewCorrectionTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route("950", ROOM)
        now = at(18)
        booking.datetime.now.return_value = now
        telegram.datetime.now.return_value = now
        self.original = {
            "message_id": 50, "date": int(now.timestamp()), "from": {"id": 9},
            "chat": {"id": ROOM, "type": "supergroup", "is_forum": True},
            "is_topic_message": True, "message_thread_id": TOPIC,
            "text": ORDER + "\n蓝色袋子放前台",
        }
        self.host.dispatch(self.original["text"], mid=50, chat=ROOM, topic=TOPIC)

    def post(self, mid, text=ORDER, *, topic=TOPIC, **data):
        self.host.dispatch(text, mid=mid, chat=ROOM, topic=topic, **data)

    def test_sender_correction_and_cc_follow_the_same_booking(self):
        for _ in range(2):
            self.post(51, reply_to_message=self.original)
        self.assertEqual(self.db.open_order_reviews(fixture.DAY), [])
        self.assertTrue(self.db.has_work_confirmation(ROOM, 50))
        row, = self.db.upcoming("950", at(18))
        self.assertEqual((row.source_message, row.target_message), (51, 51))
        self.post(52, "cc", reply_to_message=self.original)
        self.assertEqual(self.db.get(row.id).state, "cancelled")
        self.post(51, reply_to_message=self.original)
        self.assertEqual(self.db.upcoming("950", at(18)), [])

    def test_only_a_trusted_direct_same_topic_reply_links_a_matched_order(self):
        self.post(51)
        self.post(52, owner=True, topic=99, reply_to_message=self.original)
        self.post(53, **{"from": {"id": 22}}, reply_to_message=self.original)
        self.post(54, owner=True, reply_to_message=dict(self.original, forward_origin={"type": "user"}))
        self.post(55, owner=True, reply_to_message=dict(self.original, edit_date=self.original["date"]))
        self.assertFalse(self.db.has_work_confirmation(ROOM, 50))
        self.assertEqual(len(self.db.open_order_reviews(fixture.DAY)), 1)
        self.post(56, owner=True, reply_to_message=self.original)
        self.assertTrue(self.db.has_work_confirmation(ROOM, 50))
        self.assertEqual(self.db.open_order_reviews(fixture.DAY), [])
        self.assertEqual(len(self.db.upcoming("950", at(18))), 1)

    def test_a_conflicting_correction_cannot_link_or_cancel_an_unrelated_interval(self):
        self.post(51, "950 11pm 400 2h")
        self.post(52, reply_to_message=self.original)
        self.assertFalse(self.db.has_work_confirmation(ROOM, 50))
        self.assertEqual({r["reason"] for r in self.db.open_order_reviews(fixture.DAY)},
                         {"unparsed", "conflict"})
        row, = self.db.upcoming("950", at(18))
        self.assertEqual(row.source_message, 51)


if __name__ == "__main__":
    unittest.main()
