import re
import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_work_extension import at


ROOM = -1001234567001
OTHER_ROOM = -1001234567002
NATIVE_LINK = 'https://t.me/c/1234567001/41'


class OrderReviewTest(unittest.TestCase):
    private = fixture.TestOvernightBook.private

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('299', ROOM)
        self.db.set_route('280', OTHER_ROOM)
        self.posted = at(14, 2)
        telegram.datetime.now.return_value = self.posted
        booking.datetime.now.return_value = self.posted

    def view(self, uid=fixture.OWNER):
        self.assertTrue(self.private(uid, '/review'))
        payload = self.wire.call_args.args[1]
        self.assertEqual(payload['chat_id'], uid)
        return payload['text']

    def test_room_owns_the_slot_and_only_a_matching_code_sets_the_price(self):
        for _ in range(2):
            self.host.dispatch('280 316pm\n260', chat=ROOM, mid=41)
        local, = self.db.upcoming('299', self.posted)
        self.assertEqual((local.start, local.end, local.amount), (at(15, 16), at(16, 16), ''))
        self.assertEqual(self.db.upcoming('280', self.posted), [])
        self.assertNotIn(NATIVE_LINK, self.view())

        self.host.dispatch('299 5pm 1h330', chat=ROOM, mid=42)
        self.host.dispatch('280 7pm 1.5h330', chat=ROOM, mid=43)
        self.host.dispatch('280 10pm 1h', chat=ROOM, mid=44)
        slots = [(b.start, b.end, b.amount) for b in self.db.upcoming('299', self.posted)]
        self.assertEqual(slots[1:], [(at(17), at(18), '330'), (at(19), at(20, 30), ''),
                                     (at(22), at(23), '')])

    def test_done_only_closes_the_selected_case_and_replay_keeps_it_closed(self):
        self.host.dispatch('299 5pm 175', chat=ROOM, mid=38)
        ordinary, = self.db.upcoming('299', self.posted)
        self.db.flag_order_review(ROOM, 41, int(self.posted.timestamp()), '299', '280')
        review = self.view()
        self.assertIn(NATIVE_LINK, review)
        # Use the case identifier the human sees, rather than assuming it matches a Telegram or booking ID.
        case_number = re.search(r'#\s*(\d+)|/review done\s+(\d+)', review)
        self.assertIsNotNone(case_number, review)
        case_id = next(value for value in case_number.groups() if value)
        self.db.flag_order_review(ROOM, 42, int(self.posted.timestamp()), '299', '280')
        self.assertTrue(self.private(fixture.VIEWER, f'/review done {case_id}'))
        self.assertTrue(self.private(fixture.VIEWER, f'/review done {case_id}'))
        self.db.flag_order_review(ROOM, 41, int(self.posted.timestamp()), '299', '280')
        remaining = self.view()
        self.assertNotIn(NATIVE_LINK, remaining)
        self.assertIn('https://t.me/c/1234567001/42', remaining)
        self.assertEqual(self.db.upcoming('299', self.posted), [ordinary])
        self.assertEqual(self.db.upcoming('280', self.posted), [])

    def test_groups_and_unlisted_or_spoofed_private_senders_cannot_see_or_close_cases(self):
        self.db.flag_order_review(ROOM, 41, int(self.posted.timestamp()), '299', '280')
        for command in ('/review', '/review done 1'):
            self.wire.reset_mock()
            self.assertFalse(self.host.dispatch(command, chat=ROOM, owner=True))
            self.assertFalse(self.private(971, command))
            self.assertFalse(self.private(971, command, **{'from': {'id': fixture.OWNER}}))
            self.assertFalse(self.private(fixture.OWNER, command, edited=True))
            self.wire.assert_not_called()
        self.assertIn(NATIVE_LINK, self.view())

    def test_correct_room_orders_questions_and_unknown_numbers_do_not_raise_cases(self):
        self.host.dispatch('280 4pm 190', chat=OTHER_ROOM, mid=55)
        self.assertEqual(len(self.db.upcoming('280', self.posted)), 1)
        for mid, text in (
            (60, '280 4pm 190?'), (61, 'Is 280 free at 4pm?'),
            (62, '280 is that your room?'), (63, '988 4pm 190?'),
        ):
            self.host.dispatch(text, chat=ROOM, mid=mid)
        self.host.dispatch('280 4pm 190', chat=ROOM, mid=64, forward_origin={'type': 'user'})
        self.host.dispatch('280 4pm 190', chat=ROOM, mid=65, **{'from': {'id': 3, 'is_bot': True}})
        self.assertNotIn('t.me/', self.view())
        self.assertEqual(self.db.upcoming('299', self.posted), [])

    def test_queries_stay_quiet_and_private_audit_clears_when_original_is_linked(self):
        flags = {'299': ('🇹🇭', True), '280': ('🇹🇭', True)}
        self.db.import_duty(fixture.DAY, list(flags), 100, 1, 100,
                            windows=dict.fromkeys(flags, (at(11), at(27))), overnight=flags)
        self.host.dispatch('280 316pm\n260', chat=ROOM, mid=41)
        for cmd in ('/now', '/times 5pm', '/ovn', '/list 299'):
            self.assertTrue(self.private(fixture.VIEWER, cmd))
            self.assertNotIn('/review', self.wire.call_args.args[1]['text'])
            self.assertTrue(self.host.dispatch(cmd, chat=fixture.DESK))
            self.assertNotIn('/review', self.wire.call_args.args[1]['text'])
        self.assertTrue(self.private(fixture.VIEWER, '/list 280'))
        self.assertNotIn('/review', self.wire.call_args.args[1]['text'])
        self.db.reserve(ROOM, 41, '299', at(15, 16), 60, '260', work_confirmed=True)
        self.assertNotIn(NATIVE_LINK, self.view())
        self.assertTrue(self.private(fixture.OWNER, '/now'))
        self.assertNotIn('/review', self.wire.call_args.args[1]['text'])


if __name__ == '__main__':
    unittest.main()
