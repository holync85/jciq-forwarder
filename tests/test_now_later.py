import unittest
from datetime import datetime, time, timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram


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
        fixture.TestOvernightBook.confirm_checkin(self, result.booking.id)
        return result.booking.id

    def ask(self, command, now):
        booking.datetime.now.return_value = now
        telegram.datetime.now.return_value = now
        self.assertTrue(self.private(fixture.VIEWER, command))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_ready_first_then_earliest_start_across_midnight(self):
        self.roster({'222': ('🇹🇭', True), '908': ('🇹🇭', False),
                     'MM': ('🇲🇾', True), 'LX': ('🇲🇾', True), 'XX': ('🇲🇾', True)},
                    starts={'LX': self.at(24, 10), 'XX': self.at(26, 30)})
        booking_id = self.book('908', self.at(24), 60, 10)
        now = self.at(23, 42)
        expected = 'Now\n🇲🇾 MM\n🇹🇭 222\n🇲🇾 LX👉12:10am\n🇹🇭 908👉1am'
        self.assertEqual(self.ask('/Now@TestBot', now), expected)
        self.assertTrue(self.host.dispatch('/now', chat=-55, topic=77))
        self.assertEqual(booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text']), expected)
        self.assertEqual(self.wire.call_args.args[1]['message_thread_id'], 77)
        self.assertEqual(self.ask('/times 11.42pm', now), expected.replace('Now', 'Times 11.42pm', 1))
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
        self.assertEqual(self.ask('/now 2h', self.at(20)), 'Now\n🇹🇭 A1👉8:45pm\n🇹🇭 C1👉8:45pm\n\nOVN Booking\nA1👉11pm\nB1👉11pm')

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

    def test_times_shows_first_full_slot_from_requested_time_in_private_and_sp(self):
        self.roster({'MM': ('🇲🇾', True), '908': ('🇹🇭', False), '222': ('🇹🇭', True)})
        self.book('908', self.at(24), 60, 1)
        self.book('222', self.at(24), 30, 2)
        # At the time of the query both jobs are over. Midnight is in the same duty day.
        now = self.at(25, 15)
        expected = 'Times 12am\n🇲🇾 MM\n🇹🇭 222👉12:30am\n🇹🇭 908👉1am'
        self.assertEqual(self.ask('/times 12am', now), expected)
        # The same query sent before midnight must put the jobs on the next civil date.
        self.assertEqual(self.ask('/times 12am', self.at(22)), expected)
        self.assertTrue(self.host.dispatch('/times@TestBot 12am', chat=fixture.DESK, topic=7))
        reply = self.wire.call_args.args[1]
        self.assertEqual((booking._BOARD_FOOTER.sub('', reply['text']), reply['message_thread_id']), (expected, 7))
        self.assertEqual(self.ask('/times 1am', now), 'Times 1am\n🇲🇾 MM\n🇹🇭 222/908')
        # An extra short job splits 908's remaining time into gaps shorter than two hours.
        self.book('908', self.at(26), 15, 3)
        self.assertEqual(self.ask('/times 12am 2h', now),
                         'Times 12am · 2h\n🇲🇾 MM\n🇹🇭 222👉12:30am')

    def test_last_hour_shows_current_and_later_starts_until_three(self):
        self.roster({c: ('🇹🇭', True) for c in ('222', '908', '977')})
        self.book('908', self.at(24), 60, 1)
        self.book('977', self.at(26, 30), 10, 2)
        checked = self.at(26, 4)
        expected = 'Now\n🇹🇭 222/908\n🇹🇭 977👉2:40am'
        self.assertEqual(self.ask('/Now@TestBot', checked), expected)
        self.assertTrue(self.host.dispatch('/now', chat=fixture.DESK, topic=7))
        reply = self.wire.call_args.args[1]
        self.assertEqual((booking._BOARD_FOOTER.sub('', reply['text']), reply['message_thread_id']), (expected, 7))
        # The delayed start offers only the remaining 20 minutes, and becomes ready at checkout.
        self.assertEqual(self.ask('/now', self.at(26, 40)),
                         'Now\n🇹🇭 222/908/977')

    def test_last_hour_respects_shift_end_occupancy_and_overnight_margin(self):
        self.roster({c: ('🇹🇭', True) for c in ('222', '280', '299', '908', '977')})
        self.db.end_work_shift(fixture.ROOM, int(self.at(25, 50).timestamp()), '222')
        self.book('280', self.at(27, 15), 480, 1, overnight=True)
        self.book('299', self.at(27, 14), 480, 2, overnight=True)
        self.book('908', self.at(26, 4), 56, 3)
        cancelled = self.book('977', self.at(26, 4), 56, 4)
        self.db.cancel(cancelled)
        self.assertEqual(self.ask('/now', self.at(26, 59)),
                         'Now\n🇹🇭 280/977')

    def test_last_hour_fallback_is_only_for_implicit_now_before_handover(self):
        self.assertIn('今天的上班名单还没录入', self.ask('/now', self.at(26, 4)))
        self.roster({'222': ('🇹🇭', True)})
        self.assertEqual(self.ask('/now', self.at(26)), 'Now\n🇹🇭 222')
        self.assertEqual(self.ask('/now 30min', self.at(26, 4)), 'Now\n🇹🇭 222')
        for command in ('/now 1h', '/now 2h', '/times 2.04am'):
            with self.subTest(command=command):
                self.assertIn('跨过凌晨 3 点', self.ask(command, self.at(26, 4)))
        self.assertIn('今天的上班名单还没录入', self.ask('/now', self.at(27)))
