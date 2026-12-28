import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
import test_staff_pause as pause
from test_work_extension import at


ROOM = -268
ANNOUNCEMENT = 'Start working 4 pm ka'


class StartWorkingTest(unittest.TestCase):
    query = pause.StaffPauseTest.query

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('268', ROOM)
        self.db.set_route('222', -222)
        self.roster(1)

    def roster(self, revision):
        codes = ['222', '268']
        self.db.import_duty(fixture.DAY, codes, revision, revision, revision,
                            windows=dict.fromkeys(codes, (at(11), at(27))),
                            overnight=dict.fromkeys(codes, ('🇹🇭', True)))

    def post(self, text, mid, posted, chat=ROOM, **fields):
        telegram.datetime.now.return_value = posted
        booking.datetime.now.return_value = posted
        self.host.dispatch(text, chat=chat, mid=mid, **fields)

    def test_four_pm_start_is_visible_from_the_exact_minute_and_respects_bookings(self):
        self.post(ANNOUNCEMENT, 21, at(13, 5))
        self.assertEqual(self.query('/now', at(15, 59)), 'Now\n🇹🇭 222\n🇹🇭 268👉4pm')
        self.assertEqual(self.query('/times 4pm', at(15)), 'Times 4pm\n🇹🇭 222/268')
        self.assertEqual(self.query('/times 5pm', at(15)), 'Times 5pm\n🇹🇭 222/268')
        self.assertEqual(self.query('/now', at(16)), 'Now\n🇹🇭 222/268')

        self.post('268 5pm 250', 22, at(16))
        self.assertEqual(self.query('/times 4pm', at(16)).splitlines()[1:], ['🇹🇭 222/268'])
        self.assertEqual(self.query('/times 5pm', at(16)).splitlines()[1:], ['🇹🇭 222', '🇹🇭 268👉6pm'])

    def test_correction_survives_original_replay_and_roster_reimport(self):
        self.post(ANNOUNCEMENT, 31, at(13))
        self.post('Start work 5pm ka', 32, at(14))
        self.post('Start work 5pm ka', 32, at(14))
        self.post(ANNOUNCEMENT, 31, at(13))
        self.roster(2)
        self.assertEqual(self.query('/times 4pm', at(15)).splitlines()[1:], ['🇹🇭 222', '🇹🇭 268👉5pm'])
        self.assertEqual(self.query('/times 5pm', at(15)).splitlines()[1:], ['🇹🇭 222/268'])

    def test_only_native_affirmative_worker_status_changes_the_start(self):
        for mid, text in enumerate(('Start working 4 pm ka?', 'Can you start working 4pm?',
                                    'Customer wants to start working 4pm', 'In 4pm',
                                    'English → Thai:\nStart working 4pm ka'), 1):
            self.post(text, mid, at(13))
        self.post(ANNOUNCEMENT, 15, at(13), chat=fixture.DESK)
        self.post(ANNOUNCEMENT, 16, at(13), **{'from': {'id': 4, 'is_bot': True}})
        self.post(ANNOUNCEMENT, 17, at(13), forward_origin={'type': 'user'})
        self.assertEqual(self.query('/now', at(14)), 'Now\n🇹🇭 222/268')
        self.post('start work 4pm', 18, at(14))
        self.assertEqual(self.query('/now', at(15)), 'Now\n🇹🇭 222\n🇹🇭 268👉4pm')

    def test_work_group_off_is_authoritative_after_an_announcement(self):
        self.post(ANNOUNCEMENT, 21, at(13))
        self.post('OFF', 22, at(14))
        self.post('Start working 4 pm ka', 23, at(14, 30))
        for cmd in ('/now', '/ovn', '/times 5pm'):
            self.assertNotIn('268', self.query(cmd, at(16)))


if __name__ == '__main__':
    unittest.main()
