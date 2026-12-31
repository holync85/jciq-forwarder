import unittest

import test_mirror_wait as fixture
from test_work_extension import at


class CancellationContextTest(unittest.TestCase):
    post = fixture.MirrorWaitTest.post
    setUp = fixture.MirrorWaitTest.setUp

    def test_competing_walk_in(self):
        self.check_context('222 280 1s')

    def test_customer_not_seen(self):
        self.check_context('No see ctm')

    def test_mirror_in_other_workers_room(self):
        self.check_context('280 1s mirror R', mirror=True)

    def check_context(self, signal, mirror=False):
        self.post('222', 10, '222 9pm 250', at(13))
        order, = self.db.upcoming('222', at(13))
        self.post('222', 20, signal, at(15, 16))
        # An intervening message makes an unquoted CC ambiguous.
        self.post('222', 21, 'Wait', at(15, 17))
        self.post('222', 22, 'CC', at(15, 20))
        row = self.db._db.execute('SELECT proposed,decision FROM cc_trials WHERE mid=22').fetchone()
        self.assertEqual(tuple(row), (None, 'review'))
        self.assertEqual(self.db.get(order.id).state, 'sent')
        self.post('222', 23, '9pm CC', at(15, 21))
        row = self.db._db.execute('SELECT proposed FROM cc_trials WHERE mid=23').fetchone()
        self.assertEqual(row[0], None if mirror else order.id)

    def trial(self, mid):
        row = self.db._db.execute("SELECT proposed,quoted,decision FROM cc_trials WHERE mid=?", (mid,)).fetchone()
        return tuple(row)

    def test_pair_room_messages_preserve_both_independent_bookings(self):
        for code, order in [('222', '222 1130pm 950'), ('283', '283 430pm 260')]:
            self.post(code, 10, order, at(13))
            booked, = self.db.upcoming(code, at(13))
            self.post(code, 11, '3P\nR.. Which room?', at(15,17))
            self.post(code, 12, '222+283 room 600', at(15,17))
            self.post(code, 13, 'Cc', at(15,21))
            row = self.db._db.execute("SELECT proposed,decision FROM cc_trials WHERE chat=? AND mid=13",
                                      (fixture.ROOMS[code],)).fetchone()
            self.assertEqual(tuple(row), (None, 'review'))
            self.assertEqual(self.db.get(booked.id).state, 'sent')

    def test_reply_to_forwarded_mirror_preserves_later_order_on_replay(self):
        mirror = self.post('222', 10, 'bro ctm mirror now\n250/330', at(20,37))
        self.post('222', 11, '222 930pm 250', at(20,39))
        booked, = self.db.upcoming('222', at(20,40))
        for _ in range(2):
            self.post('222', 12, 'cc', at(20,41), reply_to_message=mirror)
        self.assertEqual(self.trial(12), (None,None,'review'))
        self.assertEqual(self.db.get(booked.id).state, 'sent')
        self.assertEqual(self.db._db.execute('SELECT count(*) FROM cc_trials').fetchone()[0],1)

    def test_labeled_order_quoted_after_midnight(self):
        original = self.post('283', 10, '283 booking 12.30am\n270', at(23,35))
        booked, = self.db.upcoming('283', at(23,35))
        self.assertEqual(booked.start,at(24,30))
        for _ in range(2):
            self.post('283', 11, 'CC', at(24,10), reply_to_message=original)
        self.assertEqual(self.trial(11), (booked.id,booked.id,'candidate'))
        self.assertEqual(self.db.get(booked.id).state, 'cancelled')

    def test_after_midnight_wrong_room_quote_preserves_local_order(self):
        original = self.post('222', 10, '283 12.30am 260', at(23,53))
        self.post('222', 11, '222 1am 260', at(23,54))
        booked, = self.db.upcoming('222', at(24))
        self.post('222', 12, 'CC', at(24,46), reply_to_message=original)
        self.assertIsNone(self.trial(12)[0])
        self.assertEqual(self.db.get(booked.id).state, 'sent')

    def test_quoted_labeled_evening_order_and_separate_visit(self):
        original = self.post('283', 10, '283 booking 11pm 270', at(22,35))
        booked, = self.db.upcoming('283', at(22,35))
        self.post('283', 11, 'CC', at(22,52), reply_to_message=original)
        self.assertEqual(self.trial(11), (booked.id,booked.id,'candidate'))
        self.assertEqual(self.db.get(booked.id).state, 'cancelled')

    def test_direct_quote_matches_only_original(self):
        original = self.post('222', 10, '222 245pm 250', at(13,7))
        booked, = self.db.upcoming('222', at(13,7))
        self.post('222', 11, 'Cc', at(13,20), reply_to_message=original)
        self.assertEqual(self.trial(11), (booked.id,booked.id,'candidate'))

    def test_late_decision_cannot_cancel_next_duty_day(self):
        self.post('222', 10, '222 2am 250', at(23))
        booked, = self.db.upcoming('222', at(23))
        self.post('222', 11, 'CC', at(24))
        case, = self.db._db.execute('SELECT rowid FROM cc_trials WHERE mid=11').fetchone()
        self.db.resolve_cc_trial(case, booked.id, at(27,1))
        self.assertEqual(self.db.get(booked.id).state, 'sent')
