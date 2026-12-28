import re
import unittest
from datetime import timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture
from test_work_extension import at


OFFER = 'Mirror now 320 1hr2s\n299\n283\n263'
ROOMS = {'222': -1009000222, '263': -1009000263, '283': -1009000283, '299': -1009000299}
SOURCE = {'id': 65, 'first_name': 'Desk'}
WORKER = {'id': 99, 'first_name': 'Nami'}


class MirrorWaitTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        for code, room in ROOMS.items():
            self.db.set_route(code, room)
        flags = dict.fromkeys(ROOMS, ('🇹🇭', True))
        for offset in (0, 1):
            delta = timedelta(days=offset)
            self.db.import_duty(fixture.DAY + delta, list(ROOMS), 100 + offset, 1, 100 + offset,
                                windows=dict.fromkeys(ROOMS, (at(11) + delta, at(27) + delta)), overnight=flags)
        self.clock = at(18)
        self.bot = booking.BookingBot(self.db, booking.Telegram('offline-test'), fixture.OWNER,
                                      'TestBot', clock=lambda: self.clock)

    def post(self, code, mid, text, when, *, sender=SOURCE, **fields):
        self.clock = when
        message = {'chat': {'id': ROOMS.get(code, fixture.DESK), 'type': 'supergroup'},
                   'message_id': mid, 'date': int(when.timestamp()), 'from': sender, 'text': text, **fields}
        self.bot.handle(message)
        return message

    def lists(self, when):
        self.post(None, 1000, '/now', when, sender={'id': fixture.OWNER})
        text = self.wire.call_args.args[1]['text']
        immediate, _, waiting = text.partition('Mirror 等待')
        return set(re.findall(r'\b\d{3}\b', immediate)), set(re.findall(r'\b\d{3}\b', waiting))

    def test_local_wait_no_see_and_duplicate_forward(self):
        forward = {'type': 'user', 'sender_user': SOURCE, 'date': int(at(18).timestamp())}
        self.post('299', 10, OFFER, at(18))
        self.post('283', 20, OFFER, at(18, 1), forward_origin=forward)
        self.post('222', 30, OFFER, at(18, 2))
        self.post(None, 30, OFFER, at(18, 2))
        self.assertEqual(self.lists(at(18, 3)), ({'222', '263'}, {'283', '299'}))
        for code in ROOMS:
            self.assertEqual(self.db.upcoming(code, at(11)), [])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('283', 21, 'No sse customer', at(18, 4), sender=WORKER)
        self.post('283', 22, OFFER, at(18, 5), forward_origin=forward)
        self.post('283', 23, OFFER, at(18, 6), sender={'id': 998, 'is_bot': True})
        self.assertEqual(self.lists(at(18, 7)), ({'222', '263', '283'}, {'299'}))
        self.post('299', 11, 'No see na', at(18, 8), sender=WORKER)
        self.post('299', 10, OFFER, at(18))
        self.assertEqual(self.lists(at(18, 9)), (set(ROOMS), set()))

    def test_checkin_occupies_only_its_worker_and_checkout_releases_early(self):
        for code in ('299', '283', '263'):
            self.post(code, 10, OFFER, at(18))
        self.post('299', 11, 'In2/250', at(18, 2), sender=WORKER)
        self.post('299', 12, 'In2/320', at(18, 3), sender=WORKER,
                  forward_origin={'type': 'user', 'date': int(at(18).timestamp()), 'sender_user': SOURCE})
        self.assertEqual(self.db.upcoming('299', at(11)), [])
        self.assertEqual(self.lists(at(18, 4)), ({'222'}, {'263', '283', '299'}))
        for _ in range(2):
            self.post('299', 13, 'In2/320', at(18, 5, 29), sender=WORKER)
        row, = self.db.upcoming('299', at(11))
        self.assertEqual((row.start, row.end, row.amount), (at(18, 5), at(19, 5), '320'))
        self.assertEqual(self.lists(at(18, 6))[1], {'263', '283'})
        self.assertEqual(self.db.upcoming('283', at(11)), [])
        self.post('299', 14, 'Out2', at(18, 30), sender=WORKER)
        self.assertEqual(self.db.get(row.id).end, at(18, 30))
        self.assertEqual(self.lists(at(18, 31)), ({'222', '299'}, {'263', '283'}))

    def test_unanswered_offer_expires_at_the_business_day_change(self):
        self.post('263', 10, OFFER, at(25, 30))
        self.assertIn('263', self.lists(at(26, 55))[1])
        self.post('263', 11, 'In3/320', at(27, 5), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(27)), [])
        self.assertEqual(self.lists(at(35, 5)), (set(ROOMS), set()))

    def test_bare_in_converts_one_offer_and_wait_format_matches_private_and_sp(self):
        self.post('283', 10, OFFER, at(19, 32))
        self.post(None, 20, '/now', at(19, 35), sender={'id': fixture.OWNER})
        sp = self.wire.call_args.args[1]['text']
        self.bot.handle({'chat': {'type': 'private', 'id': fixture.OWNER},
                         'from': {'id': fixture.OWNER}, 'date': int(at(19, 35).timestamp()),
                         'message_id': 21, 'text': '/now'})
        self.assertEqual(self.wire.call_args.args[1]['text'], sp)
        self.assertIn('Mirror 等待', sp)
        self.post('283', 22, 'In', at(19, 36, 39), sender=WORKER)
        row, = self.db.upcoming('283', at(19))
        self.assertEqual((row.start, row.end, row.amount), (at(19, 36), at(20, 36), '320'))
        self.assertNotIn('283', self.lists(at(19, 37))[1])

    def test_263_scheduled_slot_and_mirror_offer_remain_independent(self):
        self.post('263', 10, OFFER, at(19, 32))
        self.post('263', 11, '263 8pm 250', at(19, 37))
        scheduled, = self.db.upcoming('263', at(11))
        self.assertEqual((scheduled.start, scheduled.end, scheduled.amount),
                         (at(20), at(21), '250'))
        self.post(None, 20, '/times 8pm', at(19, 39), sender={'id': fixture.OWNER})
        self.assertIn('263👉9pm', self.wire.call_args.args[1]['text'])
        self.post('263', 12, 'In', at(19, 55), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(11)), [scheduled])
        self.post('263', 13, 'In2/250', at(19, 59), sender=WORKER)
        checked, = self.db.upcoming('263', at(11))
        self.assertEqual((checked.id, checked.amount, checked.start, checked.end),
                         (scheduled.id, '250', at(19, 59), at(20, 59)))
        self.post('263', 14, 'No see na', at(20), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(11)), [checked])


if __name__ == '__main__':
    unittest.main()
