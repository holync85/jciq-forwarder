import unittest
from types import SimpleNamespace

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_pair_overnight import ReverseDeliveryHost
import test_staff_pause as pause
from test_work_extension import at


ROOM = -299
ANNOUNCEMENT = "Can start work 8pm Mai ka"


class TestWorkResume(unittest.TestCase):
    setUp = pause.StaffPauseTest.setUp
    query = pause.StaffPauseTest.query
    roster = pause.StaffPauseTest.roster

    def post(self, text, mid, posted, *, chat=ROOM, **fields):
        telegram.datetime.now.return_value = posted
        booking.datetime.now.return_value = posted
        return self.host.dispatch(text, chat=chat, mid=mid, **fields)

    def test_actual_announcement_updates_every_view_and_keeps_original_booking(self):
        job = self.db.reserve(ROOM, 8, '299', at(11, 42), 360, '800', work_confirmed=True).booking
        fixture.TestOvernightBook.confirm_checkin(self, job.id)
        self.assertFalse(self.post(ANNOUNCEMENT, 10, at(16, 22, 37)))
        for command in ('/now', '/times 5.16pm', '/ovn'):
            with self.subTest(command=command):
                self.assertEqual(self.query(command, at(17, 16)).splitlines()[1:],
                                 ['🇹🇭 222', '🇹🇭 299👉8pm'])
        self.assertEqual(self.query('/list 299', at(17, 16)).splitlines()[1:], [
            '5.16pm-5.42pm  booking',
            '5.42pm-8pm  暂停接单', '8pm-3am  free',
        ])
        self.assertEqual(self.query('/now', at(20)), 'Now\n🇹🇭 222/299')
        self.assertEqual(self.db.upcoming('299', at(11)), [job])

    def test_later_messages_and_edits_replace_the_announced_time(self):
        self.db.set_staff_pause('299', at(16, 22), at(20))  # An existing manual correction.
        original_stamp = int(at(16, 22, 37).timestamp())
        self.db.record_work_resume(ROOM, 10, original_stamp, original_stamp,
                                   int(at(20).timestamp()), adopt_manual=True)
        self.post(ANNOUNCEMENT, 10, at(16, 22, 37))
        self.post('Can start work 7pm', 11, at(17, 10), **{'from': {'id': 158}})
        self.assertIn('299👉7pm', self.query('/now', at(17, 11)))
        last_mid = self.host.last_mid.copy()
        self.host = telegram.Host()
        self.host.last_mid.update(last_mid)
        self.db = booking.install(self.host, fixture.OWNER)
        self.addCleanup(self.db.close)
        self.post('Can start work 9pm', 11, at(17, 10), edited=True,
                  edit_date=int(at(17, 25).timestamp()), **{'from': {'id': 158}})
        self.post('Can start work 7pm', 11, at(17, 10))  # Telegram replay.
        self.post(ANNOUNCEMENT, 10, at(16, 22, 37))
        self.post('Can start work 10pm', 10, at(16, 22, 37), edited=True,
                  edit_date=int(at(17, 35).timestamp()))
        self.assertTrue(self.roster(at(11), 2))
        self.assertEqual(self.query('/now', at(18)).splitlines()[1:], ['🇹🇭 222', '🇹🇭 299👉9pm'])
        self.assertEqual(self.query('/times 9pm', at(18)).splitlines()[1:], ['🇹🇭 222/299'])

    def test_scoped_announcements_and_corrections(self):
        for mid, text in enumerate(('Can you start work 8pm?', 'Can 299 start work 8pm?',
                                    'Customer wants to start work at 8pm', '改到7pm',
                                    'English → Thai:\nCan start work 8pm Mai ka'), 1):
            self.post(text, mid, at(16))
        self.post(ANNOUNCEMENT, 21, at(16), chat=fixture.DESK)
        self.post(ANNOUNCEMENT, 22, at(16), chat=-1999)
        self.post(ANNOUNCEMENT, 23, at(16), **{'from': {'id': 100, 'is_bot': True}})
        self.post(ANNOUNCEMENT, 24, at(16), forward_origin={'type': 'user'})
        self.assertEqual(self.query('/now', at(17)), 'Now\n🇹🇭 222/299')
        self.post('晚上八点开工', 25, at(17))
        self.assertIn('299👉8pm', self.query('/now', at(17)))
        ordinary = dict(message_id=26, text='299 10pm 250', date=int(at(17, 2).timestamp()),
                        chat={'type': 'supergroup', 'id': ROOM}, **{'from': {'id': 9}})
        self.post(ordinary['text'], 26, at(17, 2))
        self.post('改到7pm', 27, at(17, 3), reply_to_message=ordinary)
        self.post('预约改到7pm', 28, at(17, 4))
        self.assertIn('299👉8pm', self.query('/now', at(17, 5)))
        announcement = dict(message_id=25, text='晚上八点开工', date=int(at(17).timestamp()),
                            chat={'type': 'supergroup', 'id': ROOM}, **{'from': {'id': 9}})
        self.post('改到7pm', 29, at(17, 6), reply_to_message=announcement)
        self.assertIn('299👉7pm', self.query('/now', at(17, 7)))
        self.assertEqual(len(self.db.upcoming('299', at(17))), 1)

    def test_after_midnight_and_end_of_pause(self):
        self.post('晚上十二点开工', 9, at(22))
        self.assertIn('299👉12am', self.query('/now', at(22)))
        self.post('Can start work 1am', 10, at(23, 30))
        self.assertIn('299👉1am', self.query('/now', at(24, 30)))
        self.assertEqual(self.query('/now', at(25)).splitlines()[1:], ['🇹🇭 222/299'])
        self.assertTrue(self.roster(at(35), 2))
        self.assertEqual(self.query('/now', at(36)), 'Now\n🇹🇭 222/299')

    def test_ordered_update_batch_exposes_new_time_to_the_following_query(self):
        host = ReverseDeliveryHost()
        ledger = booking.install(host, fixture.OWNER)
        self.addCleanup(ledger.close)

        def update(mid, chat, text, posted):
            body = {'message_id': mid, 'chat': {'id': chat, 'type': 'supergroup'},
                    'text': text, 'date': int(posted.timestamp()), 'from': {'id': 9}}
            return SimpleNamespace(update_id=mid, message=SimpleNamespace(content_type='text', json=body))

        host.process_new_updates([
            update(1, fixture.DESK, '/now', at(16, 21)),
            update(2, ROOM, ANNOUNCEMENT, at(16, 22)),
            update(3, fixture.DESK, '/now', at(16, 23)),
        ])
        replies = {p['reply_parameters']['message_id']: p['text'] for call in self.wire.call_args_list
                   for p in [call.args[1]] if p.get('chat_id') == fixture.DESK}
        self.assertNotIn(1, replies)
        self.assertEqual(host.snapshots[1], 'Now\n🇹🇭 222/299')
        self.assertEqual(booking._BOARD_FOOTER.sub('', replies[3]), 'Now\n🇹🇭 222\n🇹🇭 299👉8pm')

    def test_earlier_start_than_morning_list_does_not_release_other_blocks(self):
        flags = dict.fromkeys(('222', '299'), ('🇹🇭', True))
        self.db.import_duty(fixture.DAY, list(flags), 2, 2, 2,
                            windows={'222': (at(11), at(27)), '299': (at(15), at(27))},
                            overnight=flags)
        self.db.set_staff_pause('299', at(13, 30), at(14))
        self.post('Can start work 1pm', 10, at(11, 30))
        # A one-hour job cannot finish before the independent 13:30 pause, whereas
        # the half-hour slot ending exactly at that boundary is valid at 13:00.
        self.assertIn('299👉1pm', self.query('/times 12pm 30min', at(12)))
        self.assertIn('299👉2pm', self.query('/times 12pm', at(12)))
        self.assertIn('299👉2pm', self.query('/ovn', at(12)))
        self.assertEqual(self.query('/now', at(14)), 'Now\n🇹🇭 222/299')
