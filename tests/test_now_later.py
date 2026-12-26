import unittest
from datetime import datetime, time, timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture


class TestNowLater(unittest.TestCase):
    setUp = fixture.TestOvernightBook.setUp
    private = fixture.TestOvernightBook.private

    def at(self, hour, minute=0, second=0):
        return datetime.combine(fixture.DAY, time.min, booking.MYT) + timedelta(
            hours=hour, minutes=minute, seconds=second)

    def roster(self, flags, starts=None, ends=None):
        windows = {code: ((starts or {}).get(code, self.at(11)), (ends or {}).get(code, self.at(27)))
                   for code in flags}
        self.db.import_duty(fixture.DAY, list(flags), 100, 1, 100, windows=windows, overnight=flags)
        for code in flags:
            self.db.set_route(code, fixture.ROOM)

    def book(self, code, start, minutes, message, overnight=False):
        result = self.db.reserve(fixture.DESK, message, code, start, minutes, '1', overnight=overnight)
        self.assertEqual(result.status, 'new')
        return result.booking.id

    def ask(self, command, now):
        booking.datetime.now.return_value = now
        self.assertTrue(self.private(fixture.VIEWER, command))
        return self.wire.call_args.args[1]['text']

    def test_ready_first_then_earliest_start_across_midnight(self):
        self.roster({'222': ('🇹🇭', True), '908': ('🇹🇭', False),
                     'MM': ('🇲🇾', True), 'LX': ('🇲🇾', True), 'XX': ('🇲🇾', True)},
                    starts={'LX': self.at(24, 10), 'XX': self.at(26, 30)})
        booking_id = self.book('908', self.at(24), 60, 10)
        now = self.at(23, 42)
        expected = 'Now\n🇲🇾 MM\n🇹🇭 222\n🇲🇾 LX👉12:10am\n🇹🇭 908👉1am'
        self.assertEqual(self.ask('/Now@TestBot', now), expected)
        self.assertTrue(self.host.dispatch('/now', chat=-55, topic=77))
        self.assertEqual(self.wire.call_args.args[1]['text'], expected)
        self.assertEqual(self.wire.call_args.args[1]['message_thread_id'], 77)
        self.assertEqual(self.ask('/times 11.42pm', now), 'Times 11.42pm\n🇲🇾 MM\n🇹🇭 222')
        self.assertIn('🇹🇭 222/908', self.ask('/now', self.at(25)))
        self.db.cancel(booking_id)
        self.assertEqual(self.ask('/now', now), 'Now\n🇲🇾 MM\n🇹🇭 222/908\n🇲🇾 LX👉12:10am')

    def test_exact_full_gap_and_overnight_turnaround_for_requested_duration(self):
        self.roster({'A1': ('🇹🇭', True), 'B1': ('🇹🇭', True), 'C1': ('🇹🇭', True)})
        for i, code in enumerate(['A1', 'B1', 'C1']):
            self.book(code, self.at(19, 45), 60 + (code == 'B1'), i * 2 + 1)
            self.book(code, self.at(23) if code != 'C1' else self.at(22, 45),
                      480, i * 2 + 2, overnight=(code != 'C1'))
        # A1 has exactly 15 minutes left before OVN. C1 has an adjacent ordinary job.
        self.assertEqual(self.ask('/now 2h', self.at(20)), 'Now\n🇹🇭 A1👉8:45pm\n🇹🇭 C1👉8:45pm')

    def test_skip_short_gaps_and_round_up_checkout_seconds(self):
        self.roster({'A1': ('🇹🇭', True)})
        self.book('A1', self.at(23), 45, 1)
        self.book('A1', self.at(24, 15, 5), 30, 2)
        self.book('A1', self.at(25, 45), 90, 3)
        # Rounding up to 00:46 leaves just 59 minutes in the remaining open gap.
        self.assertEqual(self.ask('/now', self.at(23, 20)), 'Now\n暂无')
        self.assertEqual(self.ask('/now 45min', self.at(23, 20)), 'Now\n🇹🇭 A1👉12:46am')

    def test_unknown_flag_and_unbound_workers(self):
        self.db.set_route('U1', fixture.ROOM)
        self.db.set_duty(fixture.DAY, ['U1', 'UNBOUND'])
        self.book('U1', self.at(23), 60, 20)
        self.assertEqual(self.ask('/now', self.at(23, 20)), 'Now\n国旗未注明 U1👉12am')

    def test_late_start_needs_confirmed_shift_coverage_across_three_am(self):
        self.roster({'A1': ('🇹🇭', True), 'B1': ('🇲🇾', True)})
        self.book('A1', self.at(25), 90, 1)   # ends at 02:30, still a possible start
        self.book('B1', self.at(25), 120, 2)  # ends at 03:00, outside this duty day
        self.assertEqual(self.ask('/now', self.at(25, 15)), 'Now\n暂无')
        next_day = fixture.DAY + timedelta(days=1)
        self.db.import_duty(next_day, ['A1', 'B1'], 120, 2, 120,
                            windows=dict.fromkeys(['A1', 'B1'], (self.at(27), self.at(30))),
                            overnight={'A1': ('🇲🇾', True), 'B1': ('🇹🇭', True)})
        self.assertEqual(self.ask('/now', self.at(25, 15)), 'Now\n🇹🇭 A1👉2:30am')

