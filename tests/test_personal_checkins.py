import unittest

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class PersonalCheckinTest(unittest.TestCase):
    setUp = fixture.MirrorWaitTest.setUp
    post = fixture.MirrorWaitTest.post

    def test_affirmative_phrases_and_job_suffix(self):
        examples = ('The session has already started!', '客人进房了✅', 'เริ่มแล้วค่ะ',
                    'Sesi dah mula', 'Khách đã vào phòng', 'ＡＬＲＥＡＤＹ ＳＴＡＲＴＥＤ')
        for phrase in examples:
            with self.subTest(phrase=phrase):
                self.assertEqual(booking._canonical_work_checkin(phrase), 'in')
        self.assertEqual(booking._canonical_work_checkin('checked in１／２５０！'), 'in1/250')
        for phrase in ('not started', 'start tomorrow', 'not checked in', 'เริ่มแล้วไหม',
                       '还没开始', 'start?', 'guest is in the lobby', 'start work 9pm'):
            self.assertIsNone(booking._canonical_work_checkin(phrase))
        self.post('263', 10, 'The session has started', at(12, 33))
        self.assertNotIn('263', self.db.available_codes(at(12, 36), 60))

    def test_sender_confirmation_backdates_and_keeps_order_duration(self):
        order = self.post('263', 10, 'Booking 263 at 1pm RM320 2hrs', at(12))
        self.wire.reset_mock()
        unknown = self.post('263', 11, 'zip', at(13, 2), reply_to_message=order)
        self.wire.assert_not_called()
        self.assertEqual(self.db.upcoming('263', at(11))[0].start, at(13))
        # Telegram does not supply the nested reply to the order.
        anchor = {k:v for k,v in unknown.items() if k != 'reply_to_message'}
        self.post('263', 12, 'in', at(13, 6), reply_to_message=anchor)
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start,row.end), (at(13, 2),at(15, 2)))
        self.post('263', 13, 'ZIP', at(17))
        self.assertNotIn('263', self.db.available_codes(at(17, 1), 60))
        self.post('263', 14, 'zip', at(19), sender=fixture.WORKER)
        self.post('222', 15, 'zip', at(19))
        self.assertTrue({'263','222'}.issubset(self.db.available_codes(at(19), 60)))

    def test_automatic_learning_requires_independent_matching_checkout_replies(self):
        def report_and_finish(mid, hour, job, amount):
            report = self.post('263', mid, f'zip{job}/{amount}', at(hour))
            self.post('263', mid+1, f'out{job}/{amount}', at(hour, 45), reply_to_message=report)
            return report
        first = report_and_finish(10, 12, 1, 250)
        self.post('263', 12, 'out1/250', at(12, 46), reply_to_message=first)
        self.post('263', 13, 'zip', at(13))
        self.assertIn('263', self.db.available_codes(at(13, 1), 60))
        second = self.post('263', 14, 'zip2/300', at(14))
        self.post('263', 15, 'out2/250', at(14, 50), reply_to_message=second)
        self.post('263', 16, 'out2/300', at(14, 51), reply_to_message=second, sender=fixture.WORKER)
        self.assertFalse(self.db.checkin_alias_known(fixture.ROOMS['263'],'263',fixture.SOURCE['id'],'zip', 'in', 99))
        self.post('263', 17, 'out2/300', at(14, 55), reply_to_message=second)
        # Replayed pre-learning messages do not create a retrospective hour hold.
        self.bot.handle(second)
        self.assertIn('263', self.db.available_codes(at(14, 56), 60))
        self.post('263', 18, 'zip3/250', at(16, 12))
        self.assertNotIn('263', self.db.available_codes(at(16, 13), 60))
        self.assertIn('263', self.db.available_codes(at(17, 12), 60))

    def test_direct_self_confirmation_without_order_and_restart(self):
        import os
        first = self.post('263', 10, 'zip', at(13))
        self.post('263', 11, '是签到', at(13, 2), reply_to_message=first, sender=fixture.WORKER)
        self.assertIn('263', self.db.available_codes(at(13, 3), 60))
        self.post('263', 12, '是签到', at(13, 4), reply_to_message=first)
        self.assertNotIn('263', self.db.available_codes(at(13, 5), 60))
        self.assertIn('263', self.db.available_codes(at(14), 60))
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.checkin_alias_known(fixture.ROOMS['263'],'263',fixture.SOURCE['id'],'zip', 'in', 99))
