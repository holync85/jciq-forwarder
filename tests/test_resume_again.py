import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
import test_staff_pause as pause
from test_work_extension import at


ROOM = -280
ANNOUNCEMENT = 'I start work again 9 pm na ka'


class ResumeAgainTest(unittest.TestCase):
    query = pause.StaffPauseTest.query

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('280', ROOM)

    def roster(self):
        stamp = int(at(11, 7).timestamp())
        self.db.import_duty(fixture.DAY, ['280'], stamp, 31, stamp,
                            windows={'280': (at(14), at(27))}, overnight={'280': ('🇹🇭', True)})

    def post(self, text, mid, when, **fields):
        telegram.datetime.now.return_value = when
        booking.datetime.now.return_value = when
        return self.host.dispatch(text, chat=ROOM, mid=mid, **fields)

    def test_morning_message_survives_following_roster_and_existing_booking(self):
        self.post(ANNOUNCEMENT, 17, at(9, 21))
        self.roster()
        self.assertEqual(self.query('/now', at(14, 14)), 'Now\n🇹🇭 280👉9pm')
        self.assertEqual(self.query('/times 5pm', at(14, 14)), 'Times 5pm\n🇹🇭 280👉9pm')
        self.assertEqual(self.query('/times 9pm', at(14, 14)), 'Times 9pm\n🇹🇭 280')
        self.post('280 9pm 250', 20, at(14, 15))
        self.assertEqual(self.query('/times 9pm', at(14, 16)), 'Times 9pm\n🇹🇭 280👉10pm')

    def test_variants_and_a_later_start_survive_replayed_original(self):
        posted = int(at(9, 21).timestamp())
        for text in ('I start work again 9 pm na ka', 'start working again at 9pm ka',
                     'I start work 9pm na kha'):
            with self.subTest(text=text):
                self.assertEqual(booking.parse_work_resume(text, posted), (int(at(21).timestamp()), False))
        self.roster()
        self.post(ANNOUNCEMENT, 17, at(9, 21))
        self.post('I start work again 10pm na ka', 19, at(13, 40))
        self.post(ANNOUNCEMENT, 17, at(9, 21))
        self.assertEqual(self.query('/now', at(14, 14)), 'Now\n🇹🇭 280👉10pm')

    def test_booking_chatter_and_secondhand_messages_are_not_worker_announcements(self):
        self.roster()
        for mid, text in enumerate(('Can you start work again 9 pm na ka?',
                                    'I start work again 9 pm na ka?',
                                    'I start work again 9 pm tomorrow na ka',
                                    'Customer start work again 9 pm na ka',
                                    'English → Thai:\n' + ANNOUNCEMENT), 1):
            self.post(text, mid, at(9, 21))
        self.post(ANNOUNCEMENT, 14, at(9, 21), quote={'text': '9pm'})
        self.post(ANNOUNCEMENT, 15, at(9, 21), forward_origin={'type': 'user'})
        self.post(ANNOUNCEMENT, 16, at(9, 21), **{'from': {'id': 14, 'is_bot': True}})
        self.assertEqual(self.query('/now', at(14, 14)), 'Now\n🇹🇭 280')


if __name__ == '__main__':
    unittest.main()
