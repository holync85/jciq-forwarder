import unittest

import test_mirror_wait as mirror
from test_work_extension import at


class MirrorReturnCheckinTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post

    def held_checkins(self):
        return self.db._db.execute("""SELECT message_id,reason FROM work_order_reviews
            WHERE group_code='283' AND automatic_outcome='checkin_hold' AND closed=1
            ORDER BY message_id""").fetchall()

    def original(self):
        return self.post('283', 10, mirror.OFFER, at(19, 32))

    def decline(self):
        return self.post('283', 11, 'No sse customer', at(19, 36), sender=mirror.WORKER)

    def checkin(self, mid, **fields):
        return self.post('283', mid, 'In2/320', at(20), sender=mirror.WORKER, **fields)

    def test_only_explicit_return_checkin_starts_without_extending_old_wait(self):
        original = self.original()
        self.decline()
        self.post('283', 12, 'Cc', at(19, 37))
        self.post('283', 13, 'customer returned', at(19, 45))
        payment = self.post('283', 14, 'Bank ka', at(19, 50))
        self.assertEqual(self.db.upcoming('283', at(19)), [])
        self.checkin(15, reply_to_message=payment)
        self.assertEqual(self.db.upcoming('283', at(19)), [])
        reviews = self.held_checkins()
        self.assertEqual([(r['message_id'],r['reason']) for r in reviews], [(15, 'checkin')])
        for _ in range(2):
            self.checkin(16, reply_to_message=original)
        row, = self.db.upcoming('283', at(19))
        self.assertEqual((row.start,row.end,row.amount), (at(20),at(21),'320'))
        self.assertIn('283', self.db.mirror_waiting_codes(at(19, 35)))
        for when in (at(19, 36), at(19, 50), at(20)):
            self.assertNotIn('283', self.db.mirror_waiting_codes(when))
        self.post('283', 17, 'cc', at(20, 1), reply_to_message=original)
        self.checkin(18, reply_to_message=original)
        self.assertEqual(self.db.get(row.id).state, 'cancelled')
        self.assertEqual(self.db.upcoming('283', at(20)), [])

    def test_an_explicit_cc_after_decline_prevents_return(self):
        original = self.original()
        self.decline()
        self.post('283', 12, 'cc', at(19, 45), reply_to_message=original)
        self.decline()  # Redelivery must not revert explicit cancellation.
        self.checkin(13, reply_to_message=original)
        self.assertEqual(self.db.upcoming('283', at(19)), [])
        self.assertEqual([r['message_id'] for r in self.held_checkins()], [13])

    def test_unquoted_later_checkin_yields_to_known_regular_booking(self):
        self.original()
        self.decline()
        self.post('283', 13, '283 8pm 320', at(19, 45))
        ordinary, = self.db.upcoming('283', at(19))
        self.checkin(14)
        checked, = self.db.upcoming('283', at(19))
        self.assertEqual(ordinary.id, checked.id)
        self.assertEqual(checked.source_message, 13)
        self.assertEqual(self.db.open_order_reviews(mirror.fixture.DAY), [])

    def test_old_unknown_closure_requires_verified_native_decline_replay(self):
        original = self.original()
        self.decline()
        self.db._db.execute('UPDATE mirror_offers SET close_reason=NULL')
        self.checkin(12, reply_to_message=original)
        self.assertEqual(self.db.upcoming('283', at(19)), [])
        self.decline()
        self.checkin(13, reply_to_message=original)
        row, = self.db.upcoming('283', at(19))
        self.assertEqual((row.start, row.end), (at(20), at(21)))


if __name__ == '__main__':
    unittest.main()
