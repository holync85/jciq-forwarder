import os
import unittest
from datetime import timedelta

import sp_booking_plugin as booking
import test_now_later as slots
import test_ovnbook as fixture
import test_source_topics as telegram


class TestShiftEnd(unittest.TestCase):
    setUp = fixture.TestOvernightBook.setUp
    private = fixture.TestOvernightBook.private
    at = slots.TestNowLater.at
    ask = slots.TestNowLater.ask
    book = slots.TestNowLater.book
    mm_room = -9984

    def roster(self, day_offset=0, revision=1):
        day = fixture.DAY + timedelta(days=day_offset)
        offset = 24 * day_offset
        windows = dict.fromkeys(('MM', '908'), (self.at(11 + offset), self.at(27 + offset)))
        flags = {'MM': ('🇲🇾', True), '908': ('🇹🇭', True)}
        self.db.import_duty(day, list(flags), revision, revision, revision,
                            windows=windows, overnight=flags)
        self.db.set_route('MM', self.mm_room)
        self.db.set_route('908', self.mm_room - 1)

    def post(self, text, posted, *, chat=None, mid=51, **fields):
        telegram.datetime.now.return_value = posted
        return self.host.dispatch(text, chat=self.mm_room if chat is None else chat,
                                  mid=mid, forum=False, **fields)

    def test_cutoff_persists_across_midnight_reimports_and_restart(self):
        self.roster()
        cutoff = self.at(23, 56)
        self.post('我放工了', cutoff)
        self.post('我放工了', cutoff)
        self.post('OFF', self.at(24, 5), mid=52)
        self.roster(revision=2)
        check = self.at(24, 10)
        for cmd in ('/now', '/times 12am', '/ovn'):
            self.assertNotIn('MM', self.ask(cmd, check), cmd)
            self.assertIn('908', self.ask(cmd, check), cmd)
        # A one-hour historical query can end at the actual cutoff, but cannot pass it.
        self.assertIn('MM', self.ask('/times 10.56pm', check))
        self.assertNotIn('MM', self.ask('/times 10.57pm', check))
        self.assertNotIn('MM', self.ask('/times 11.56pm', check))
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.assertNotIn('MM', reopened.available_codes(check, 60))
        # A sign-off just after midnight is part of the same business day.
        self.post('放工', self.at(24, 6), chat=self.mm_room - 1)
        self.assertEqual(self.ask('/now', check), 'Now\n暂无')
        self.roster(day_offset=1, revision=3)
        self.assertIn('🇲🇾 MM', self.ask('/now', self.at(36)))
        self.assertIn('🇹🇭 908', self.ask('/ovn', self.at(36)))

    def test_off_removes_waiting_line_and_preserves_orders(self):
        self.roster()
        cutoff = self.at(23, 56)
        ended_job = self.book('MM', self.at(24), 60, 101)
        overnight = self.book('MM', self.at(13), 480, 102, overnight=True)
        cancelled = self.book('MM', self.at(23), 30, 103)
        self.db.cancel(cancelled)
        self.assertIn('MM👉1am', self.ask('/now', cutoff))
        self.assertIn('MM👉1am', self.ask('/ovn', cutoff))
        before = self.db.overnight_orders(fixture.DAY)
        self.post('off', cutoff)
        for cmd in ('/now', '/times 12am', '/ovn'):
            self.assertNotIn('MM', self.ask(cmd, self.at(24, 10)), cmd)
        self.assertEqual(self.db.overnight_orders(fixture.DAY), before)
        ordinary = self.db.get(ended_job)
        self.assertEqual((ordinary.start, ordinary.end), (self.at(24), self.at(25)))
        self.assertNotEqual(ordinary.state, 'cancelled')
        self.assertNotEqual(self.db.get(overnight).state, 'cancelled')
        self.assertEqual(self.db.get(cancelled).state, 'cancelled')
        self.db.cancel(ended_job)
        self.assertNotIn('MM', self.ask('/now', self.at(24, 15)))

    def test_only_affirmative_group_status_and_unambiguous_route_apply(self):
        self.roster()
        cutoff = self.at(23, 56)
        for text in ('没放工', '我放工了吗', 'off?', 'off tomorrow', 'office', '908 off', 'MM\n908 12am 250'):
            self.post(text, cutoff)
        self.post('off', cutoff, chat=fixture.DESK)
        self.post('off', cutoff, chat=-91515)
        self.post('off', cutoff, edited=True)
        self.post('off', cutoff, forward_origin={'type': 'user'})
        self.post('off', cutoff, **{'from': {'id': 21, 'is_bot': True}})
        self.assertIn('MM', self.ask('/now', cutoff))
        self.db.set_route('X9', self.mm_room)
        self.post('O f f', cutoff)
        self.post('off', cutoff)
        self.assertIn('MM', self.ask('/now', cutoff))
        self.post('MM OFF', cutoff)
        self.assertNotIn('MM', self.ask('/now', cutoff))
        self.assertIn('908', self.ask('/now', cutoff))
