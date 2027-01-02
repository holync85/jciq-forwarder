import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
import test_staff_pause as pause
from test_work_extension import at


ROOM = -812


class WorkDayAuditTest(unittest.TestCase):
    query = pause.StaffPauseTest.query

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('812', ROOM)
        self.roster(1)

    def roster(self, revision):
        self.db.import_duty(fixture.DAY, ['812'], revision, revision, revision,
                            windows={'812': (at(15), at(27))},
                            overnight={'812': ('🇹🇭', True)})

    def post(self, text, mid, posted, **fields):
        telegram.datetime.now.return_value = posted
        booking.datetime.now.return_value = posted
        self.host.dispatch(text, chat=ROOM, mid=mid, **fields)
        return {'text': text, 'message_id': mid, 'date': int(posted.timestamp()),
                'chat': {'id': ROOM, 'type': 'supergroup'}, 'from': fields.get('from', {'id': 9})}

    def test_reported_english_and_thai_times(self):
        for text, hour in (
            ('Today I start work 3pm ka', 15),
            ("i'm ready 11.00 am", 11),
            ('3PM START WORK', 15),
            ('เริ่มงาน 13.00', 13),
            ('เริ่มงานตามเวลาค่ะ11.ooน', 11),
        ):
            with self.subTest(text=text):
                self.assertEqual(booking.parse_work_resume(text, int(at(10).timestamp())),
                                 (int(at(hour).timestamp()), False))

    def test_reports_must_announce_this_workers_time_for_this_day(self):
        for text in ('Today I start work 3pm ka?', 'Are you ready 11.00 am?',
                     'Customer ready 11.00 am', 'She is ready 11.00 am', 'Ready ka',
                     'I am ready 11.00 am tomorrow', '3PM START WORK tomorrow',
                     'เริ่มงาน 13.00 ไหม', 'พรุ่งนี้เริ่มงาน 13.00',
                     '812 3pm 175'):
            with self.subTest(text=text):
                self.assertIsNone(booking.parse_work_resume(text, int(at(10).timestamp())))

    def test_late_report_advances_roster_without_releasing_an_appointment(self):
        self.post('812 5pm 190', 10, at(11, 1))
        jobs = self.db.upcoming('812', at(11))
        self.assertEqual([(b.start, b.end) for b in jobs], [(at(17), at(18))])
        self.assertEqual(self.query('/now', at(11, 18)), 'Now\n🇹🇭 812👉3pm')

        message = self.post('เริ่มงาน 11.00', 11, at(11, 23))
        self.roster(2)
        self.assertEqual(self.query('/times 11am', at(11, 24)), 'Times 11am\n🇹🇭 812')
        self.assertEqual(self.query('/now', at(11, 24)), 'Now\n🇹🇭 812')
        self.assertEqual(self.query('/times 5pm', at(11, 24)), 'Times 5pm\n🇹🇭 812👉6pm')

        self.post('Chg 3pm', 13, at(12, 30), reply_to_message=message)
        self.post(message['text'], 11, at(11, 23))
        self.post('Chg 3pm', 13, at(12, 30), reply_to_message=message)
        self.roster(3)
        self.assertEqual(self.query('/times 11am', at(12, 31)), 'Times 11am\n🇹🇭 812')
        self.assertEqual(self.query('/now', at(12, 31)), 'Now\n🇹🇭 812👉3pm')
        self.assertEqual(self.query('/now', at(15)), 'Now\n🇹🇭 812')
        self.assertEqual(self.db.upcoming('812', at(11)), jobs)

    def test_short_correction_requires_a_reply_to_a_recorded_shift(self):
        self.post('Today I start work 1pm ka', 20, at(10))
        order = self.post('812 9pm 190 2hrs2s', 21, at(10, 5))
        reserved = self.db.upcoming('812', at(10))
        self.assertEqual([(row.start, row.end) for row in reserved], [(at(21), at(23))])
        self.post('Chg 3pm', 22, at(10, 10), reply_to_message=order)
        self.post('Chg 3pm', 23, at(10, 15))
        self.post('11.00 am', 24, at(10, 20))
        revised = self.db.upcoming('812', at(10))
        self.assertEqual([(row.id, row.start, row.end) for row in revised],
                         [(reserved[0].id, at(15), at(17))])
        self.assertEqual(self.query('/now', at(11)), 'Now\n🇹🇭 812👉1pm')

    def test_clock_reply_only_answers_a_native_shift_question_in_the_same_room(self):
        for mid, prompt in enumerate(('What time is the booking?', 'What time will the customer arrive?'), 30):
            original = self.post(prompt, mid, at(10))
            self.post('12pm', mid + 10, at(10, 5), reply_to_message=original)
        prompt = self.post('What time do you start work?', 50, at(10, 10), **{'from': {'id': 81}})
        forwarded_prompt = dict(prompt, forward_origin={'type': 'user'})
        other_room = dict(prompt, chat={'id': -813, 'type': 'supergroup'})
        for mid, original in ((51, forwarded_prompt), (52, other_room)):
            self.post('12pm', mid, at(10, 12), reply_to_message=original)
        self.assertEqual(self.query('/now', at(11)), 'Now\n🇹🇭 812👉3pm')

        self.post('12pm', 53, at(10, 15), reply_to_message=prompt)
        self.assertEqual(self.query('/now', at(11)), 'Now\n🇹🇭 812👉12pm')


if __name__ == '__main__':
    unittest.main()
