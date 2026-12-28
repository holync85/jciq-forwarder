import unittest
from datetime import timedelta

import test_work_overnight as work


class TimeFirstWorkTest(unittest.TestCase):
    original = work.TestWorkOvernight.original

    def setUp(self):
        work.TestWorkOvernight.setUp(self)
        self.db.set_route('482', work.GROUP)

    def test_native_clock_first_order_blocks_once_and_cc_releases_it(self):
        text = '8pm 482 1hr2s 340'
        self.original(text, mid=10)
        self.original(text, mid=10)
        row, = self.db.upcoming('482', work.NOW)
        start = work.NOW.replace(hour=20, minute=0)
        self.assertEqual((row.start, row.end, row.amount), (start, start + timedelta(hours=1), '340'))
        self.assertEqual(self.db.overnight_orders(work.NOW.date()), [])
        self.wire.assert_not_called()
        self.original('CC', mid=20, reply_to_message={'message_id': 10, 'chat': {'id': work.GROUP}})
        self.assertEqual(self.db.get(row.id).state, 'cancelled')

    def test_canonical_sp_order_and_time_first_work_copy_match_in_either_order(self):
        bookings = [
            (['sp', 'work'], '8.15pm', 10),
            (['work', 'sp'], '10.30pm', 20),
        ]
        for sides, clock, mid in bookings:
            for side in sides:
                if side == 'sp':
                    self.original(f'482 {clock} 450 2h', mid=mid, chat=work.SOURCE)
                else:
                    self.original(f'{clock} 482 2h2s RM450', mid=mid + 1)
            self.assertTrue(self.db.has_work_confirmation(work.GROUP, mid + 1))
        self.assertEqual(len(self.db.upcoming('482', work.NOW)), 2)
        self.wire.assert_not_called()

    def test_other_groups_and_unsafe_or_ambiguous_messages_cannot_register_the_worker(self):
        self.db.set_route('T72', -82)
        text = '8pm 482 1hr2s 340'
        self.original(text, mid=10, chat=-82)
        self.original(text, mid=11, chat=work.SOURCE)
        self.original(text, mid=12, forward_origin={'type': 'user'})
        self.original(text, mid=13, **{'from': {'id': 99, 'is_bot': True}})
        self.original(text + '?', mid=14)
        self.original('8pm 482 or T71 1hr2s 340', mid=15)
        self.assertEqual(self.db.upcoming('482', work.NOW), [])
