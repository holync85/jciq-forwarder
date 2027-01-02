import unittest
from datetime import datetime, time, timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture


class TestTimes(unittest.TestCase):
    setUp = fixture.TestOvernightBook.setUp
    private = fixture.TestOvernightBook.private

    def post_roster(self):
        self.day = booking.duty_day(fixture.CLOCK)
        self.open = datetime.combine(self.day, time(11), booking.MYT)
        self.close = self.open + timedelta(hours=16)
        codes = ['A1', 'A2', 'B1', 'C1']
        windows = dict.fromkeys(codes, (self.open, self.close))
        windows['C1'] = (self.open.replace(hour=22), self.close)
        metadata = {'A1':('🇲🇾', True), 'A2':('🇹🇭', False), 'B1':('🇹🇭', True), 'C1':('🇲🇾🇹🇭', True)}
        self.db.import_duty(self.day, codes, 100, 1, 100, windows=windows, overnight=metadata)
        self.db.set_route('Z1', fixture.ROOM)
        windows['Z1'] = (self.open, self.close)
        self.db.import_duty(self.day, codes + ['Z1'], 101, 2, 101, windows=windows)

    def result(self, command):
        self.assertTrue(self.private(fixture.VIEWER, command))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_same_service_day_after_midnight_shared_bookings_and_exact_boundaries(self):
        self.post_roster()
        evening = self.open.replace(hour=21, minute=30)
        self.db.reserve(fixture.DESK, 1, 'A1', evening, 60, '8')
        self.db.reserve(fixture.DESK, 2, 'A2', evening - timedelta(minutes=30), 30, '8')
        self.db.reserve(fixture.DESK, 3, 'B1', evening + timedelta(minutes=60), 30, '8')
        self.db.reserve(fixture.DESK, 4, 'A2', self.close.replace(hour=0), 60, '8')
        for bid, in self.db._db.execute('SELECT id FROM bookings'):
            fixture.TestOvernightBook.confirm_checkin(self, bid)
        bookings = self.db.upcoming('A2', self.open)
        later = '\n🇲🇾🇹🇭 C1👉10pm\n🇲🇾 A1👉10:30pm'
        expected = 'Times 9.30pm\n🇹🇭 A2/B1\n国旗未注明 Z1' + later
        for command in ['/Times 9.30pm', '/times@TestBot 9:30PM', '/TIMES 21:30', '/times 9:30 pm']:
            self.assertEqual(self.result(command), expected)
        longer = '\n🇹🇭 A2\n国旗未注明 Z1' + later + '\n🇹🇭 B1👉11pm'
        self.assertEqual(self.result('/Times 9.30pm 2小时'), 'Times 9.30pm · 2h' + longer)
        self.assertEqual(self.result('/Times 9.30pm 90min'), 'Times 9.30pm · 90min' + longer)
        self.assertIn('🇲🇾 A1', self.result('/times 12am'))
        self.assertIn('🇹🇭 A2👉1am', self.result('/times 12am').splitlines())
        self.assertIn('🇹🇭 A2/B1', self.result('/times 12pm'))
        self.assertIn('🇲🇾🇹🇭 C1👉10pm', self.result('/times 9pm').splitlines())
        self.assertIn('C1', self.result('/times 11pm'))
        self.assertEqual(self.db.upcoming('A2', self.open), bookings)

    def test_business_hours_duration_and_missing_roster(self):
        for value in ['03:00', '10:59', '4am']:
            self.assertIn('11:00 至凌晨 03:00 前', self.result('/times '+value))
        for value in ['', 'abc', '25:00', '9:99pm', '13pm', '9', '21:30 who']:
            self.assertIn('/times 9.30pm', self.result('/times '+value))
        self.assertIn('还没录入', self.result('/times 11am'))
        self.post_roster()
        self.assertIn('还没齐', self.result('/times 2.30am'))
        self.assertIn('Times 2am\n', self.result('/times 2am'))
        self.db.import_duty(self.day + timedelta(days=1), ['A1'], 200, 2, 200,
                            windows={'A1':(self.close, self.close + timedelta(hours=2))},
                            overnight={'A1':('🇹🇭', True)})
        self.assertEqual(self.result('/times 2:30am'), 'Times 2.30am\n🇲🇾 A1')
        self.db.set_duty(self.day, [])
        self.assertEqual(self.result('/times 9pm'), 'Times 9pm\n暂无')

    def test_group_and_private_routing_and_read_only_permissions(self):
        self.post_roster()
        for user in [fixture.VIEWER, fixture.OWNER]:
            self.assertTrue(self.private(user, '/TiMeS@TestBot 9pm'))
            self.assertEqual(self.wire.call_args.args[1]['chat_id'], user)
        self.assertTrue(self.host.dispatch('/times 21:00', chat=-55, topic=7))
        self.assertEqual(self.wire.call_args.args[1]['message_thread_id'], 7)
        self.assertTrue(self.host.dispatch('/times 9pm', chat=-34, forum=False, chat_type='group'))
        self.wire.reset_mock()
        self.assertFalse(self.private(151, '/times 9pm'))
        self.assertFalse(self.private(fixture.VIEWER, '/times 9pm', **{'from':{'id':fixture.OWNER}}))
        self.assertFalse(self.private(fixture.VIEWER, '/times 9pm', sender_chat={'id':fixture.DESK}))
        self.assertFalse(self.host.dispatch('/times@test_other_bot 9pm', topic=7))
        self.assertFalse(self.host.dispatch('/times 9pm', topic=7, edited=True))
        self.assertFalse(self.private(fixture.VIEWER, '/agenda A1'))
        self.wire.assert_not_called()
