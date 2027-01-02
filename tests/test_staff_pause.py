import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as source
from test_work_extension import at


class StaffPauseTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('299', -299)
        self.db.set_route('222', -222)
        self.roster(at(11), 1)

    def roster(self, opens, message_id):
        flags = {code: ('🇹🇭', True) for code in ('222', '299')}
        closes = opens + (at(27) - at(11))
        return self.db.import_duty(opens.date(), list(flags), message_id, message_id, message_id,
                                   windows=dict.fromkeys(flags, (opens, closes)), overnight=flags)

    def query(self, command, when):
        booking.datetime.now.return_value = when
        source.datetime.now.return_value = when
        self.assertTrue(self.host.dispatch(command, chat=fixture.DESK))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_break_after_existing_booking_survives_roster_refresh(self):
        original = self.db.reserve(-299, 10, '299', at(11, 42), 360, '800', work_confirmed=True).booking
        fixture.TestOvernightBook.confirm_checkin(self, original.id)
        self.db.set_staff_pause('299', at(16, 22), at(20))
        self.db.set_staff_pause('299', at(16, 22), at(20))
        self.assertTrue(self.roster(at(11), 2))
        self.assertEqual(self.db.upcoming('299', at(11)), [original])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        for command in ('/now', '/times 5.18pm', '/ovn'):
            with self.subTest(command=command):
                self.assertEqual(self.query(command, at(17, 18)).splitlines()[1:],
                                 ['🇹🇭 222', '🇹🇭 299👉8pm'])
        schedule = self.query('/list 299', at(17, 18))
        self.assertEqual(schedule.splitlines()[1:], [
            '5.18pm-5.42pm  booking',
            '5.42pm-8pm  暂停接单', '8pm-3am  free',
        ])
        for command in ('/now', '/ovn', '/times 8pm'):
            self.assertEqual(self.query(command, at(20)).splitlines()[1:], ['🇹🇭 222/299'])
        self.assertTrue(self.roster(at(35), 3))
        self.assertEqual(self.query('/now', at(41, 18)).splitlines()[1:], ['🇹🇭 222/299'])

    def test_start_and_end_touching_pause_are_allowed(self):
        self.db.set_staff_pause('299', at(16, 22), at(20))
        self.assertEqual(self.query('/times 3.22pm', at(11)).splitlines()[1:], ['🇹🇭 222/299'])
        self.assertEqual(self.query('/times 3.23pm', at(11)).splitlines()[1:],
                         ['🇹🇭 222', '🇹🇭 299👉8pm'])
        self.assertEqual(self.query('/times 8pm', at(11)).splitlines()[1:], ['🇹🇭 222/299'])
