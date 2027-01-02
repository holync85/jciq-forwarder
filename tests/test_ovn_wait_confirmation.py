import sys
import unittest
from datetime import datetime, timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture


class TestOvernightHolds(unittest.TestCase):
    private = fixture.TestOvernightBook.private

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.today = datetime(2027, 1, 2, 15, tzinfo=booking.MYT)
        self.set_clock(self.today)
        self.db.bind_overnight_reference_group(-501)
        self.rooms = {'251': -251, '268': -268, '920': -920}
        for code, room in self.rooms.items():
            self.db.set_route(code, room)
        opening = self.today.replace(hour=11)
        self.db.import_duty(opening.date(), list(self.rooms), 1, 1, 1,
                            windows={c: (opening, opening+timedelta(hours=16)) for c in self.rooms},
                            overnight={c: ('🇹🇭', True) for c in self.rooms})

    def set_clock(self, now):
        booking.datetime.now.return_value = now
        sys.modules['test_source_topics'].datetime.now.return_value = now

    def reference(self, mid, text, **fields):
        msg = dict(chat={'id': -501}, date=int(self.today.timestamp())+mid, message_id=mid,
                   text=text, **{'from': {'id': 71}}, **fields)
        self.db.observe_overnight_reference(msg)
        return msg

    def room_order(self, code, start):
        order = booking.WorkOvernight(code, 'Desk', start, 480, 'OVN 8H', 750, 0)
        self.assertEqual(self.db.record_work_overnight(self.rooms[code], 1, order), 'recorded')

    def ask(self, command):
        self.private(fixture.OWNER, command)
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_room_confirmation_and_six_pm_cutoff(self):
        self.reference(10, '2/1 251 12am OVN 8h')
        self.reference(11, '2/1 268 11pm OVN 8h')
        self.reference(12, '3/1 268 11pm OVN 8h')
        self.room_order('251', self.today.replace(hour=0)+timedelta(days=1))
        self.room_order('920', self.today.replace(hour=23))
        self.set_clock(self.today.replace(hour=17, minute=59, second=59))
        self.assertEqual(self.ask('/ovn'), 'Ovn list\n暂无\n\nOvn Booking wait confirm\n268👉11pm')
        self.assertNotIn('booking', self.ask('/now').lower())
        self.assertNotIn('268', self.db.available_codes(self.today.replace(hour=23), 60))
        self.set_clock(self.today.replace(hour=18))
        self.assertEqual(self.ask('/ovn'), 'Ovn list\n🇹🇭 268')
        self.assertIn('268', self.db.available_codes(self.today.replace(hour=23), 60))
        codes = [c for o in self.db.overnight_orders(self.today.date()) for c in o.codes]
        self.assertCountEqual(codes, ['251', '920'])
        self.assertTrue(self.db.overnight_reference_slots('268', self.today.date()+timedelta(days=1)))
        self.room_order('268', self.today.replace(hour=23))
        self.assertNotIn('268', self.ask('/ovn'))
        self.assertIn('268', self.ask('/ovnbook'))

    def test_cc_releases_only_the_intended_hold(self):
        original = self.reference(1, '2/1 251 11pm OVN 8h')
        self.reference(2, '2/1 268 11pm OVN 8h')
        self.reference(3, 'cc')
        self.assertIn('251👉11pm', self.ask('/ovn'))
        self.assertIn('268👉11pm', self.ask('/ovn'))
        self.reference(4, 'cc', reply_to_message=original)
        self.assertNotIn('251👉11pm', self.ask('/ovn'))
        self.reference(3, 'cc')
        self.assertIn('268👉11pm', self.ask('/ovn'))
        self.reference(5, 'cc 268')
        self.assertNotIn('wait confirm', self.ask('/ovn'))
