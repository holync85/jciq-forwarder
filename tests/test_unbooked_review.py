import unittest

from test_overlap_boards import assert_room_notice
import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_work_extension import at


ROOM = -1001234567950
LINK = 'https://t.me/c/1234567950/'
HEADER = '950 11.30pm 250'
UNPARSED = HEADER + '\n蓝色袋子放前台'


class UnbookedReviewTest(unittest.TestCase):
    private = fixture.TestOvernightBook.private

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('950', ROOM)
        self.posted = at(17, 28)
        telegram.datetime.now.return_value = self.posted
        booking.datetime.now.return_value = self.posted

    def monitor_room(self):
        self.db.set_duty(fixture.DAY, ['950'])
        return booking._LiveAvailabilityBoards(self.db, booking.Telegram('offline'), fixture.OWNER, 'testbot')

    def reviews(self, uid=fixture.OWNER):
        self.assertTrue(self.private(uid, '/review'))
        response = self.wire.call_args.args[1]
        self.assertEqual(response['chat_id'], uid)
        return response['text']

    def test_unrecognized_footer_yields_one_private_case_for_the_native_original(self):
        boards = self.monitor_room()
        for _ in range(2):
            self.host.dispatch(UNPARSED, chat=ROOM, mid=71)
        self.assertEqual(self.db.upcoming('950', self.posted), [])
        boards.refresh(at(17, 29))
        boards.refresh(at(17, 30))
        self.assertEqual(len(self.wire.call_args_list), 1)
        method, alert = self.wire.call_args.args
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(alert['chat_id'], fixture.OWNER)
        self.assertIn(LINK + '71', alert['text'])
        self.assertTrue(alert['text'].strip())
        self.assertFalse(self.host.dispatch('/review', chat=ROOM, owner=True))
        self.assertFalse(self.private(9999, '/review'))
        for call in self.wire.call_args_list:
            payload = call.args[1]
            if payload['chat_id'] in (ROOM, 9999):
                self.assertNotIn(LINK, payload['text'])
        for uid in (fixture.OWNER, fixture.VIEWER):
            report = self.reviews(uid)
            self.assertIn('950', report)
            self.assertEqual(report.count(LINK + '71'), 1)

    def test_other_number_in_room_reserves_local_worker_once(self):
        self.db.set_route('280', -1001234567280)
        for _ in range(2):
            self.host.dispatch('280 11.30pm\n250', chat=ROOM, mid=76)
        row, = self.db.upcoming('950', self.posted)
        self.assertEqual((row.amount, row.source_message), ('', 76))
        self.assertNotIn(LINK + '76', self.reviews())
        self.assertEqual(self.db.upcoming('280', self.posted), [])

    def test_rate_limited_alert_retries_the_original_after_the_retry_deadline(self):
        boards = self.monitor_room()
        self.wire.side_effect = [booking.SendRejected('rate limit', 429, 90),
                                 {'message_id': 102}]
        self.host.dispatch(UNPARSED, chat=ROOM, mid=77)
        boards.refresh(at(17,29))
        self.assertEqual(self.wire.call_count, 1)
        self.host.dispatch(UNPARSED, chat=ROOM, mid=77)
        boards.refresh(at(17,29))
        self.assertEqual(self.wire.call_count, 1)
        later = at(17, 34)
        booking.datetime.now.return_value = later
        telegram.datetime.now.return_value = later
        boards.refresh(later)
        boards.refresh(later)
        self.assertEqual(self.wire.call_count, 2)
        first, retry = (call.args[1] for call in self.wire.call_args_list)
        self.assertEqual(retry, first)
        self.assertEqual(retry['chat_id'], fixture.OWNER)
        self.assertIn(LINK + '77', retry['text'])

    def test_recognized_footer_and_a_matched_duplicate_need_no_review(self):
        for mid in (72, 73, 73):
            self.host.dispatch(HEADER + '\n中国人熟客\ncash', chat=ROOM, mid=mid)
        row, = self.db.upcoming('950', self.posted)
        self.assertEqual((row.start, row.end), (at(23, 30), at(24, 30)))
        self.wire.assert_not_called()
        self.assertNotIn(LINK, self.reviews())

    def test_price_on_the_next_line_is_recorded_without_requesting_review(self):
        self.host.dispatch("950 11.30pm\n250\n付款方式：cash", chat=ROOM, mid=88)
        row, = self.db.upcoming('950', self.posted)
        self.assertEqual((row.start, row.end, row.amount), (at(23, 30), at(24, 30), '250'))
        self.wire.assert_not_called()
        self.assertNotIn(LINK, self.reviews())

    def test_conflict_flags_the_new_original_only_and_preserves_the_booked_interval(self):
        self.host.dispatch('950 11pm 750 2h', chat=ROOM, mid=74)
        for _ in range(2):
            self.host.dispatch(HEADER, chat=ROOM, mid=75)
        original, new = self.db.upcoming('950', self.posted)
        self.assertEqual((original.start, original.end, original.amount), (at(23), at(25), '750'))
        self.assertEqual((new.start, new.end, new.amount), (at(23,30), at(24,30), '250'))
        assert_room_notice(self, self.posted, ROOM, 60, '950')
        self.assertNotIn(LINK + '75', self.reviews())

    def test_nonorders_and_other_chats_create_no_review(self):
        for mid, text in enumerate((
            HEADER + '?',
            HEADER + '\n客户问还有空吗',
            HEADER + '\n取消',
            'PRICE LIST\n' + HEADER + '\nTOTAL CASH',
        ), 80):
            self.host.dispatch(text, chat=ROOM, mid=mid)
        self.host.dispatch(UNPARSED, chat=ROOM, mid=90, edited=True)
        self.host.dispatch(UNPARSED, chat=ROOM, mid=91, forward_origin={'type': 'user'})
        self.host.dispatch(UNPARSED, chat=ROOM, mid=92, **{'from': {'id': 99, 'is_bot': True}})
        self.host.dispatch(UNPARSED, chat=fixture.DESK, mid=93)
        self.assertNotIn('https://t.me/', self.reviews())


if __name__ == '__main__':
    unittest.main()
