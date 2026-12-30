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
