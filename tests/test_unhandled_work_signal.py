import unittest

import test_mirror_wait as mirror
from test_work_extension import at


class UnhandledWorkSignalTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post

    def signals(self):
        return self.db._db.execute("SELECT * FROM work_order_reviews WHERE day=? ORDER BY id",
                                   (mirror.fixture.DAY.isoformat(),)).fetchall()

    def reviews(self):
        return [(r['group_code'], r['message_id'], r['reason'])
                for r in self.signals()]

    def test_unmatched_priced_checkin_blocks_immediately_until_original_hour_ends(self):
        self.post('263', 10, 'in1/250', at(12, 33, 49))
        self.post('263', 10, 'in1/250', at(12, 33, 49))
        case, = self.signals()
        self.assertEqual(case["automatic_outcome"], "checkin_hold")
        self.assertFalse(self.db.open_order_reviews(mirror.fixture.DAY))
        self.assertEqual(case['hold_ends'], int(at(13, 33).timestamp()))
        for command in ('/now', '/times 12.36pm', '/ovn'):
            self.post(None, 20, command, at(12, 36), sender={'id': mirror.fixture.OWNER})
            result = self.wire.call_args.args[1]['text'].splitlines()
            self.assertIn('🇹🇭 263👉1:33pm', result)
            self.assertNotIn('263', result[1])
        self.assertIn(('booked', int(at(12, 33).timestamp()), int(at(13, 33).timestamp())),
                      self.db.worker_schedule('263', mirror.fixture.DAY).slots)
        self.db.close_order_review(case['id'])
        self.assertNotIn('263', self.db.available_codes(at(13, 32), 60))
        self.assertIn('263', self.db.available_codes(at(13, 33), 60))

    def test_unmatched_start_words_block_from_message_time_without_a_price(self):
        cases = [('222', 'In'), ('263', 'w'), ('283', 'START'), ('299', 'Start 1/250')]
        for code, signal in cases:
            for _ in range(2):
                self.post(code, 20, signal, at(12, 33, 49))
        self.assertEqual(len(self.reviews()), len(cases))
        self.post(None, 30, '/now', at(12, 36), sender={'id': mirror.fixture.OWNER})
        result = self.wire.call_args.args[1]['text']
        for code, _ in cases:
            self.assertIn(f'🇹🇭 {code}👉1:33pm', result)
        self.assertEqual(set(self.db.available_codes(at(13, 33), 60)), set(mirror.ROOMS))

    def test_start_alias_keeps_matched_duration_and_native_reply_anchor(self):
        original = self.post('263', 15, 'Booking 263 at 1pm RM320 2hrs', at(12))
        signal = self.post('263', 16, 'W', at(13, 4), reply_to_message=original)
        for _ in range(2):
            self.bot.handle(signal)
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start, row.end), (at(13, 4), at(15, 4)))
        self.assertEqual(self.reviews(), [])
        self.post('263', 17, 'out', at(14), reply_to_message=signal)
        self.assertEqual(self.db.get(row.id).end, at(14))

    def test_other_text_and_non_worker_messages_do_not_start_a_job(self):
        for mid, text in enumerate(('start?', 'waiting', 'we can start later', 'start work 9pm', 'w?'), 10):
            self.post('263', mid, text, at(12))
        self.post(None, 20, 'w', at(12))
        self.post('263', 21, 'w', at(12), forward_origin={'type': 'user'})
        self.post('263', 22, 'start', at(12), sender={'id': 10, 'is_bot': True})
        self.assertFalse(self.db._db.execute('SELECT 1 FROM checkin_holds').fetchone())
        self.assertEqual(self.db.upcoming('263', at(11)), [])

    def test_realistic_unmatched_native_signals_report_to_their_own_room(self):
        samples = (
            ('222', 'My shift starts after dinner', 'shift'),
            ('263', '我上班时间还要和前台确认', 'shift'),
            ('283', 'หนูจะเริ่มงานหลังอาหาร', 'shift'),
            ('299', 'Booking 299 at 11pm', 'unparsed'),
            ('283', 'check-in #2 / RM350 #trf', 'checkin'),
            ('222', 'check-in 320 #bank\ncash desk', 'checkin'),
        )
        for mid, (code, text, reason) in enumerate(samples, 10):
            for _ in range(2):
                self.post(code, mid, text, at(19))
            self.assertIn((code, mid, reason), self.reviews())
            self.assertEqual(self.db.upcoming(code, at(19)), [])
        self.assertEqual(len(self.reviews()), len(samples))
        for _ in range(2):
            self.post('263', 22, '', at(19), photo=[{'file_id': 'x'}], caption='In2/320 #bank')
        self.assertEqual(self.reviews().count(('263', 22, 'checkin')), 1)
        self.assertEqual(self.db.upcoming('263', at(19)), [])
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY), [])

    def test_confirmed_bookings_and_resumes_remain_quiet_on_redelivery(self):
        for _ in range(2):
            self.post('263', 11, 'I start work 9 pm', at(18))
            self.post('263', 12, '263 10pm 320', at(19))
            self.post('263', 13, 'In2/320', at(21, 55))
        self.assertEqual(len(self.db.upcoming('263', at(19))), 1)
        self.assertEqual(self.reviews(), [])

    def test_clear_own_bookings_use_the_regular_ledger_and_signoffs_end_the_shift(self):
        for _ in range(2):
            self.post('299', 10, 'Booking 299 at 11pm RM320 2hrs', at(18))
            self.post('263', 11, '', at(18), photo=[{'file_id': 'sample'}], caption='263 @ 10pm 收250')
            self.post('283', 12, '我已经下班了', at(19))
            self.post('222', 13, 'หนูเลิกงานแล้วค่ะ', at(19))
        for code, start, end, price in [('299', 23, 25, '320'), ('263', 22, 23, '250')]:
            row, = self.db.upcoming(code, at(19))
            self.assertEqual((row.start, row.end, row.amount), (at(start), at(end), price))
        self.assertEqual(mirror.MirrorWaitTest.lists(self, at(19, 5))[0], {'299', '263'})
        self.assertEqual(self.reviews(), [])

    def test_questions_payment_discussion_foreign_code_and_copied_text(self):
        for mid, text in enumerate((
                'What time is your shift?', 'I am clocking out if the client cancels',
                'My shift starts when?', 'I am not off duty', '我今天几点上班',
                'In the lobby', 'Check-in at the hotel later', 'Bank RM320',
                'Price list\nBooking 263 at 10pm RM320', 'Book 299 at 9pm RM320',
                'Booking 263 at 9pm RM0', 'Are you booking 263 at 9pm RM320?',
                'Booking 263 at 9pm RM320\nBooking 299 at 9pm RM320',
                'In1/250 #bank\ncc first',
                '🇬🇧 English → 🇹🇭 Thai:\nI am clocking out',
        ), 30):
            self.post('263', mid, text, at(20))
        self.post('263', 60, 'I am clocking out', at(20), sender={'id': 99, 'is_bot': True})
        self.post('263', 61, 'I am clocking out', at(20), forward_origin={'type': 'user'})
        self.post(None, 62, 'I am clocking out', at(20))
        self.post('263', 63, 'In2/320 #bank', at(20), edit_date=1)
        self.post('263', 64, '', at(20), photo=[{'file_id': 'x'}], caption='RM320')
        self.assertEqual(self.reviews(), [])


if __name__ == '__main__':
    unittest.main()
