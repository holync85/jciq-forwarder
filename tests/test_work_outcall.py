import unittest
from types import SimpleNamespace

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as telegram
from test_pair_overnight import ReverseDeliveryHost
from test_work_extension import at


ROOM = -977
OTHER = -222
DETAIL = '977 2h2s\n\n司机收420+80'
DEPART = '现在出发'
LOBBY = 'Jeans 6.00pm lobby'


def native(mid, text, chat, when):
    return {'message_id': mid, 'date': int(when.timestamp()), 'text': text,
            'chat': {'id': chat, 'type': 'supergroup'}, 'from': {'id': 9}}


class WorkOutcallTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        flags = dict.fromkeys(('222', '977'), ('🇹🇭', True))
        self.db.set_route('977', ROOM)
        self.db.set_route('222', OTHER)
        self.db.import_duty(fixture.DAY, list(flags), 100, 1, 100,
                            windows=dict.fromkeys(flags, (at(11), at(27))), overnight=flags)

    def post(self, text, mid, when, chat=ROOM, **fields):
        telegram.datetime.now.return_value = when
        booking.datetime.now.return_value = when
        return self.host.dispatch(text, mid=mid, chat=chat, forum=False, **fields)

    def query(self, command, when):
        self.assertTrue(self.post(command, None, when, chat=fixture.DESK))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def detail(self):
        photo = {'message_id': 5, 'date': int(at(17, 30).timestamp()), 'photo': [],
                 'chat': {'type': 'supergroup', 'id': ROOM}, 'from': {'id': 91}}
        self.post(DETAIL, 10, at(17, 30, 10), reply_to_message=photo)

    def test_group_departure_is_visible_to_the_very_next_query(self):
        host = ReverseDeliveryHost()
        ledger = booking.install(host, fixture.OWNER)
        self.addCleanup(ledger.close)

        def update(mid, text, group, when):
            return SimpleNamespace(update_id=mid, message=SimpleNamespace(
                content_type='text', json=native(mid, text, group, when)))

        host.process_new_updates([
            update(1, '/now', fixture.DESK, at(17, 24)),
            update(2, DETAIL, ROOM, at(17, 30, 10)),
            update(3, DEPART, ROOM, at(17, 30, 25)),
            update(4, LOBBY, ROOM, at(17, 34)),
            update(5, '/now', fixture.DESK, at(17, 36)),
        ])
        replies = {p['reply_parameters']['message_id']: p['text'] for call in self.wire.call_args_list
                   for p in [call.args[1]] if p.get('chat_id') == fixture.DESK}
        self.assertNotIn(1, replies)
        self.assertEqual(host.snapshots[1], 'Now\n🇹🇭 222/977')
        self.assertNotIn('222/977', replies[5])
        self.assertNotIn('977', ledger.available_codes(at(17, 36), 60))

    def test_cancel_reply_to_original_releases_once_and_duplicates_do_not_reopen(self):
        self.detail()
        self.post(DEPART, 11, at(17, 30, 25))
        self.post(LOBBY, 12, at(17, 34))
        self.assertNotIn('977', self.db.available_codes(at(17, 36), 60))
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('cc', 13, at(17, 37), reply_to_message=native(10, DETAIL, ROOM, at(17, 30, 10)))
        self.detail()
        self.post(DEPART, 11, at(17, 30, 25))
        self.post(LOBBY, 12, at(17, 34))
        self.assertEqual(self.query('/now', at(17, 38)), 'Now\n🇹🇭 222/977')
        self.assertEqual(self.db.upcoming('977', at(17)), [])

    def test_chatter_forwarded_translated_and_wrong_group_do_not_create_jobs(self):
        self.post(DETAIL, 2, at(17, 28), chat=OTHER)
        self.post(DETAIL, 3, at(17, 28), forward_origin={'type':'user'})
        self.post(DETAIL, 4, at(17, 28), **{'from': {'id': 111, 'is_bot': True}})
        self.post('中文 → Thai:\n'+DETAIL, 5, at(17, 29))
        self.post('977 2h2s?\n司机收420+80', 6, at(17, 29))
        self.post(DEPART, 7, at(17, 30))
        self.post(LOBBY, 8, at(17, 34))
        self.assertEqual(self.query('/now', at(17, 36)), 'Now\n🇹🇭 222/977')
        self.assertFalse(self.db.upcoming('977', at(17)))
        self.assertFalse(self.db.upcoming('222', at(17)))

    def test_cancel_pending_before_departure_then_ignore_a_late_driver_update(self):
        self.detail()
        self.post('取消', 11, at(17, 31), reply_to_message=native(10, DETAIL, ROOM, at(17, 30, 10)))
        self.post(DEPART, 12, at(17, 32))
        self.post(LOBBY, 13, at(17, 34))
        self.assertEqual(self.query('/now', at(17, 36)), 'Now\n🇹🇭 222/977')
        self.assertEqual(self.db.upcoming('977', at(17)), [])

    def test_existing_sp_booking_is_linked_once_and_cancellation_releases_the_worker(self):
        start = at(18)
        mirrored = self.db.reserve(fixture.DESK, 501, '977', start, 120, '500').booking
        self.db.claim(mirrored.id)
        self.db.mark_sent(mirrored.id, 502)
        self.post(DETAIL, 510, at(17, 59))
        self.post(DEPART, 511, at(18, 0, 1))
        self.post(LOBBY, 512, at(18, 0, 5))
        self.post('In1.3', 513, at(18, 0, 9))
        self.assertEqual([r.id for r in self.db.upcoming('977', at(17))], [mirrored.id])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('cc', 514, at(18, 1), reply_to_message=native(510, DETAIL, ROOM, at(17, 59)))
        self.assertEqual(self.db.upcoming('977', at(18)), [])
        self.assertEqual(self.query('/now', at(18, 2)), 'Now\n🇹🇭 222/977')

    def test_sp_cannot_forward_another_job_during_confirmed_departure(self):
        self.detail()
        self.post(DEPART, 11, at(17, 30, 25))
        self.wire.reset_mock()
        self.post('977 5.40pm 250', 601, at(17, 31), chat=fixture.DESK)
        self.assertIsNone(self.db.lookup(fixture.DESK, 601))
        paid_forwards = [p for call in self.wire.call_args_list for p in [call.args[1]]
                         if p.get('chat_id') == ROOM]
        self.assertEqual(paid_forwards, [])

    def test_lobby_is_a_meeting_time_and_two_hours_start_at_actual_checkin(self):
        self.detail()
        self.post(DEPART, 11, at(17, 30, 25))
        self.post(LOBBY, 12, at(17, 34), **{'from': {'id': 71}})
        self.post('Ok', 13, at(17, 35), **{'from': {'id': 92}})
        self.host = telegram.Host()
        self.db = booking.install(self.host, fixture.OWNER)
        self.addCleanup(self.db.close)
        for cmd in ('/now', '/times 6pm', '/ovn'):
            self.assertNotIn('977', self.query(cmd, at(18, 1)), cmd)
        pending = self.query('/list 977', at(18, 1))
        self.assertIn('外出途中，等待确认开单时间', pending)
        self.assertNotIn('5.30pm', pending)
        self.assertEqual(self.db.upcoming('977', at(17)), [])
        self.post('In1.3', 14, at(18, 12, 37), **{'from': {'id': 92}})
        self.post('in', 15, at(18, 21))
        rows = self.db.upcoming('977', at(17))
        self.assertEqual([(r.start, r.end, r.amount) for r in rows], [(at(18, 12), at(20, 12), '500')])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        for cmd in ('/now', '/times 7pm', '/ovn'):
            self.assertEqual(self.query(cmd, at(18, 21)).splitlines()[1:],
                             ['🇹🇭 222', '🇹🇭 977👉8:12pm'])
        schedule = self.query('/list 977', at(18, 21))
        self.assertNotIn('外出途中', schedule)
        self.assertIn('6.21pm-8.12pm  booking', schedule)
        self.assertEqual(self.query('/now', at(20, 12)), 'Now\n🇹🇭 222/977')
        self.post('取消', 16, at(18, 25), reply_to_message=native(14, 'In1.3', ROOM, at(18, 12, 37)))
        self.assertEqual(self.query('/now', at(18, 25)), 'Now\n🇹🇭 222/977')
        self.assertEqual(self.db.upcoming('977', at(17)), [])
