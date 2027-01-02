import unittest

import sp_booking_plugin as booking

import test_source_topics as telegram
import test_now_later as slots
import test_ovnbook as fixture


class TestWorkerList(unittest.TestCase):
    setUp = fixture.TestOvernightBook.setUp
    private = fixture.TestOvernightBook.private
    at = slots.TestNowLater.at
    book = slots.TestNowLater.book
    roster = slots.TestNowLater.roster

    def query(self, command='/List@TestBot 222'):
        self.assertTrue(self.private(fixture.VIEWER, command))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def schedule(self):
        return self.db.worker_schedule('222', fixture.DAY)

    def test_group_and_private_schedule_from_current_business_day(self):
        # The fixture's clock is 00:15 on the following calendar date.
        self.roster({'222': ('🇹🇭', True)}, starts={'222': self.at(14)})
        self.book('222', self.at(24), 60, 11)
        before = self.db.upcoming('222', self.at(11))
        text = self.query()
        self.assertEqual(text.splitlines(), [
            '🇹🇭 222',
            '12.15am-1am  booking',
            '1am-3am  free',
        ])
        self.assertTrue(self.host.dispatch('/LIST 222', chat=fixture.DESK, topic=8))
        sent = self.wire.call_args.args[1]
        self.assertEqual((booking._BOARD_FOOTER.sub('', sent['text']), sent['chat_id'], sent['message_thread_id']), (text, fixture.DESK, 8))
        self.assertTrue(self.host.dispatch('/list 222', chat=-87, chat_type='group', forum=False))
        self.assertEqual(booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text']), text)
        self.assertEqual(self.db.upcoming('222', self.at(11)), before)
        self.wire.reset_mock()
        self.assertFalse(self.private(148, '/list 222'))
        self.assertFalse(self.host.dispatch('/list@OtherBot 222', chat=fixture.DESK))
        self.assertFalse(self.host.dispatch('/list 222', chat=fixture.DESK, edited=True))
        self.wire.assert_not_called()

    def test_buffer_actual_bookings_and_cancellation(self):
        self.roster({'222': ('🇹🇭', True)})
        self.book('222', self.at(2), 600, 1, overnight=True)  # Previous business day, ends at noon.
        edge = self.book('222', self.at(22, 35), 19, 2)
        result = self.db.reserve(fixture.DESK, 3, '222', self.at(23), 480,
                                 '9876', overnight=True, origin='PRIVATE-SOURCE')
        self.assertEqual(result.status, 'new')
        fixture.TestOvernightBook.confirm_checkin(self, result.booking.id)
        expected = [('overnight', self.at(2), self.at(12)),
                    ('free', self.at(12), self.at(22, 35)),
                    ('booked', self.at(22, 35), self.at(22, 54)),
                    ('buffer', self.at(22, 54), self.at(23)),
                    ('overnight', self.at(23), self.at(31))]
        self.assertEqual(list(self.schedule().slots), [
            (kind, int(left.timestamp()), int(right.timestamp())) for kind, left, right in expected])
        telegram.datetime.now.return_value = self.at(21, 10, 47)
        text = self.query()
        self.assertEqual(text.splitlines(), [
            '🇹🇭 222',
            '9.10pm-10.35pm  free',
            '10.35pm-10.54pm  booking',
            '10.54pm-11pm  Ovn standby',
            '11pm-7am  booking (OVN)',
        ])
        for value in ['9876', 'PRIVATE-SOURCE', 'RM']:
            self.assertNotIn(value, text)
        self.db.cancel(edge)
        self.db.cancel(result.booking.id)
        self.assertEqual([kind for kind, *_ in self.schedule().slots], ['overnight', 'free'])
        self.assertIn('9.10pm-3am  free', self.query())

    def test_signed_off_worker_retains_actual_reservations(self):
        self.roster({'222': ('🇹🇭', True)}, starts={'222': self.at(14)})
        self.book('222', self.at(24), 60, 1)
        self.assertEqual(self.db.end_work_shift(fixture.ROOM, int(self.at(23, 56).timestamp()), '222'), '222')
        report = self.schedule()
        self.assertEqual(report.ended_at, int(self.at(23, 56).timestamp()))
        self.assertEqual([kind for kind, *_ in report.slots], ['free', 'booked'])
        self.assertEqual(report.slots[0][2], report.ended_at)
        text = self.query()
        self.assertEqual(text.splitlines(), [
            '🇹🇭 222', '已放工', '12.15am-1am  booking',
        ])

    def test_screenshot_remaining_slots_at_message_time_and_exact_boundaries(self):
        self.roster({'222': ('🇹🇭', True)})
        self.book('222', self.at(17), 60, 1)
        self.book('222', self.at(23), 480, 2, overnight=True)
        # The processing clock is 00:15 the next morning. Use the original command time.
        telegram.datetime.now.return_value = self.at(21, 10, 59)
        self.assertEqual(self.query().splitlines(), [
            '🇹🇭 222', '9.10pm-10.45pm  free', '10.45pm-11pm  Ovn standby',
            '11pm-7am  booking (OVN)',
        ])
        telegram.datetime.now.return_value = self.at(22, 45)
        self.assertEqual(self.query().splitlines()[1:], [
            '10.45pm-11pm  Ovn standby', '11pm-7am  booking (OVN)',
        ])
        telegram.datetime.now.return_value = self.at(23)
        self.assertEqual(self.query().splitlines()[1:], ['11pm-7am  booking (OVN)'])

    def test_roster_flags_header_and_future_shift(self):
        self.roster({'222': ('🇲🇾🇹🇭', True)}, starts={'222': self.at(14)})
        telegram.datetime.now.return_value = self.at(13)
        self.assertEqual(self.query().splitlines(), ['🇲🇾🇹🇭 222', '2pm-3am  free'])
        self.db.set_duty(fixture.DAY, ['X1'])
        self.db.set_route('X1', fixture.ROOM)
        self.assertEqual(self.query('/list X1').splitlines()[0], 'X1')

    def test_noon_midnight_and_precise_times(self):
        self.roster({'222': ('🇹🇭', True)})
        self.book('222', self.at(12), 720, 1)
        self.book('222', self.at(24, 5, 7), 30, 2)
        telegram.datetime.now.return_value = self.at(11, 5)
        self.assertEqual(self.query().splitlines()[1:], [
            '11.05am-12pm  free',
            '12pm-12am  booking',
            '12am-12.05.07am  free',
            '12.05.07am-12.35.07am  booking',
            '12.35.07am-3am  free',
        ])

    def test_lookup_states_and_usage(self):
        self.assertIn('/list 222', self.query('/list'))
        self.assertIn('/list 222', self.query('/list 222 908'))
        self.db.set_route('222', fixture.ROOM)
        self.assertEqual(self.schedule().status, 'missing_roster')
        self.assertIn('还没录入', self.query())
        self.db.set_duty(fixture.DAY, ['A1'])
        self.assertEqual(self.schedule().status, 'off_duty')
        self.assertIn('未排班', self.query())
        self.assertIn('未找到', self.query('/list X998'))
