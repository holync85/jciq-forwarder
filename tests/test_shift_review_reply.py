import unittest

import test_mirror_wait as mirror
from test_work_extension import at


class ShiftReviewReplyTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post

    def pending(self, mid):
        original = self.post('263', mid, 'Shift notice', at(17), sender=mirror.WORKER)
        self.db.flag_unbooked_review(mirror.ROOMS['263'], mid, original['date'], '263', 'shift')
        return original

    def remaining(self):
        return [r['message_id'] for r in self.db.open_order_reviews(mirror.fixture.DAY)]

    def test_direct_confirmations_resolve_only_their_own_shift_case(self):
        first, second = self.pending(10), self.pending(11)
        self.post('263', 12, 'Start work 8pm', at(17, 2), sender=mirror.WORKER, reply_to_message=first)
        self.assertEqual(self.remaining(), [11])
        self.post('263', 13, 'off', at(18), sender=mirror.SOURCE, reply_to_message=second)
        self.assertEqual(self.remaining(), [11])
        self.post('263', 14, 'off', at(18, 2), sender=mirror.WORKER, reply_to_message=second)
        self.assertEqual(self.remaining(), [])
        self.assertEqual(self.db.reconcile_intake(at(18, 3)), [])

    def test_next_day_and_other_group_do_not_resolve_original_case(self):
        original = self.pending(10)
        self.post('283', 11, 'off', at(18), sender=mirror.WORKER, reply_to_message=original)
        self.post('263', 12, 'off', at(35, 5), sender=mirror.WORKER, reply_to_message=original)
        self.assertEqual(self.remaining(), [10])


if __name__ == '__main__':
    unittest.main()
