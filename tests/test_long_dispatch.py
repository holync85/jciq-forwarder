import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_work_extension import at


ROOM = -711
CODE = 'T71'
TRIP = """send now
Maple Lodge, North Entrance

T71
24h 650
fee 40
ttl 690

depo 90
690-90=blc600"""


class LongDispatchTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route(CODE, ROOM)
        self.db.set_route('T72', -712)
        for offset in (0, 24):
            self.db.import_duty(at(11+offset).date(), [CODE], 10, 10, 10,
                                windows={CODE: (at(11+offset), at(27+offset))},
                                overnight={CODE: ('🇹🇭', True)})

    def post(self, text, mid, when, *, chat=ROOM, **fields):
        telegram.datetime.now.return_value = when
        booking.datetime.now.return_value = when
        return self.host.dispatch(text, chat=chat, mid=mid, forum=False, **fields)

    def test_departure_blocks_immediately_and_full_duration_starts_at_numbered_in(self):
        self.post(TRIP, 11, at(15, 21, 42))
        self.post(TRIP, 11, at(15, 21, 42))
        self.assertEqual(self.db.available_codes(at(15, 22), 60), [])
        self.assertEqual(self.db.overnight_codes(at(17)), [])
        self.assertEqual(self.db.available_codes(at(36), 60), [])
        self.assertEqual(self.db.upcoming(CODE, at(15)), [])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('In 2 690', 12, at(15, 54, 11))
        self.post('In 2 690', 12, at(15, 54, 11))
        self.post('in', 13, at(16, 1))
        jobs = self.db.upcoming(CODE, at(15))
        self.assertEqual([(b.start, b.end, b.amount) for b in jobs], [(at(15, 54), at(39, 54), '690')])
        self.assertEqual(self.db.available_codes(at(39, 53), 60), [])
        self.assertEqual(self.db.available_codes(at(39, 54), 60), [CODE])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])

    def test_first_complete_edit_uses_original_departure_time_and_keeps_accepted_detail(self):
        original = at(15, 19, 44)
        self.post('send now\nMaple Lodge\nT71', 21, original)
        self.assertEqual(self.db.available_codes(at(15, 20), 60), [CODE])
        self.post(TRIP, 21, original, edited=True, edit_date=int(at(15, 30).timestamp()))
        self.assertEqual(self.db.available_codes(at(15, 20), 60), [])
        changed = TRIP.replace('650', '660').replace('690', '700').replace('600', '610')
        self.post(changed, 21, original, edited=True, edit_date=int(at(15, 35).timestamp()))
        self.post('In1.2', 22, at(16, 9))
        self.assertEqual([(r.start, r.amount) for r in self.db.upcoming(CODE, at(15))], [(at(16, 9), '690')])

    def test_unconfirmed_language_inconsistent_totals_and_wrong_routes_do_not_block(self):
        for mid, text in enumerate((TRIP.replace('send now', 'send now?'), TRIP.replace('ttl 690', 'ttl 680'),
                                    TRIP.replace('depo 90', 'depo 99'), TRIP.replace('=blc600', '=blc610'),
                                    TRIP.replace('690-90', '660-60'), TRIP.replace('24h', '4h')), 30):
            self.post(text, mid, at(15))
        self.post(TRIP, 40, at(15), quote={'text': 'send now'})
        self.post(TRIP, 41, at(15), forward_origin={'type': 'user'})
        self.post(TRIP, 42, at(15), **{'from': {'id': 9, 'is_bot': True}})
        self.post(TRIP, 43, at(15), chat=-712)
        self.db.set_route('T72', ROOM)
        self.post(TRIP, 44, at(15))
        self.assertEqual(self.db.available_codes(at(15, 1), 60), [CODE])

    def test_cancelled_dispatch_cannot_be_reopened_by_an_edit_or_replay(self):
        self.post(TRIP, 52, at(15))
        self.post('cc', 53, at(15, 10), reply_to_message={'message_id': 52, 'chat': {'id': ROOM}})
        self.post(TRIP, 52, at(15), edited=True, edit_date=int(at(15, 12).timestamp()))
        self.post(TRIP, 52, at(15))
        self.assertEqual(self.db.available_codes(at(15, 29), 60), [CODE])
        self.post('In', 54, at(15, 30))
        # A fresh unlinked check-in holds one hour independently of the cancelled dispatch.
        self.assertEqual(self.db.available_codes(at(15, 30), 60), [])
        self.assertEqual(self.db.available_codes(at(16, 30), 60), [CODE])
        self.assertEqual(self.db.upcoming(CODE, at(15)), [])

    def test_matching_preexisting_travel_keeps_departure_and_extends_old_3am_cutoff(self):
        posted = int(at(15, 20, 52).timestamp())
        self.db.queue_outcall(ROOM, 61, 0, posted, CODE, 1440, 650, 40)
        self.post('现在出发', 62, at(15, 24, 12))
        self.assertEqual(self.db.available_codes(at(37), 60), [CODE])
        self.post(TRIP, 61, at(15, 20, 52))
        self.assertEqual(self.db.available_codes(at(37), 60), [])
        with self.db._lock:
            row = self.db._db.execute('SELECT departed,departure_mid,closing FROM work_outcalls '
                                      'WHERE chat=? AND original=?', (ROOM, 61)).fetchone()
        self.assertEqual(tuple(row), (int(at(15, 24).timestamp()), 62, int(at(39, 24).timestamp())))


if __name__ == '__main__':
    unittest.main()
