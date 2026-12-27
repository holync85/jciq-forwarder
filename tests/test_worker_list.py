import unittest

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
        return self.wire.call_args.args[1]['text']

    def schedule(self):
        return self.db.worker_schedule('222', fixture.DAY)

    def test_group_and_private_schedule_from_current_business_day(self):
        # The fixture's clock is 00:15 on the following calendar date.
        self.roster({'222': ('🇹🇭', True)}, starts={'222': self.at(14)})
        self.book('222', self.at(24), 60, 11)
        before = self.db._db.total_changes
        text = self.query()
        self.assertEqual(text.splitlines(), [
            '🇹🇭 222',
            '次日 00:15–01:00  booking',
            '次日 01:00–03:00  free',
        ])
        self.assertTrue(self.host.dispatch('/LIST 222', chat=fixture.DESK, topic=8))
        sent = self.wire.call_args.args[1]
        self.assertEqual((sent['text'], sent['chat_id'], sent['message_thread_id']), (text, fixture.DESK, 8))
        self.assertTrue(self.host.dispatch('/list 222', chat=-87, chat_type='group', forum=False))
        self.assertEqual(self.wire.call_args.args[1]['text'], text)
        self.assertEqual(self.db._db.total_changes, before)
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
            '21:10–22:35  free',
            '22:35–22:54  booking',
            '22:54–23:00  Ovn standby',
            '23:00–次日 07:00  booking (OVN)',
        ])
        for value in ['9876', 'PRIVATE-SOURCE', 'RM']:
            self.assertNotIn(value, text)
        self.db.cancel(edge)
        self.db.cancel(result.booking.id)
        self.assertEqual([kind for kind, *_ in self.schedule().slots], ['overnight', 'free'])
        self.assertIn('21:10–次日 03:00  free', self.query())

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
            '🇹🇭 222', '已放工', '次日 00:15–01:00  booking',
        ])

    def test_screenshot_remaining_slots_at_message_time_and_exact_boundaries(self):
        self.roster({'222': ('🇹🇭', True)})
        self.book('222', self.at(17), 60, 1)
        self.book('222', self.at(23), 480, 2, overnight=True)
        # The processing clock is 00:15 the next morning. Use the original command time.
        telegram.datetime.now.return_value = self.at(21, 10, 59)
        self.assertEqual(self.query().splitlines(), [
            '🇹🇭 222', '21:10–22:45  free', '22:45–23:00  Ovn standby',
            '23:00–次日 07:00  booking (OVN)',
        ])
        telegram.datetime.now.return_value = self.at(22, 45)
        self.assertEqual(self.query().splitlines()[1:], [
            '22:45–23:00  Ovn standby', '23:00–次日 07:00  booking (OVN)',
        ])
        telegram.datetime.now.return_value = self.at(23)
        self.assertEqual(self.query().splitlines()[1:], ['23:00–次日 07:00  booking (OVN)'])

    def test_roster_flags_header_and_future_shift(self):
        self.roster({'222': ('🇲🇾🇹🇭', True)}, starts={'222': self.at(14)})
        telegram.datetime.now.return_value = self.at(13)
        self.assertEqual(self.query().splitlines(), ['🇲🇾🇹🇭 222', '14:00–次日 03:00  free'])
        self.db.set_duty(fixture.DAY, ['X1'])
        self.db.set_route('X1', fixture.ROOM)
        self.assertEqual(self.query('/list X1').splitlines()[0], 'X1')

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
