import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import sp_booking_plugin as booking
import test_work_overnight as work


POSTED = datetime(2026, 12, 28, 13, 10, tzinfo=booking.MYT)
START = POSTED.replace(minute=30)
ORDER = '276 2hour 2s 420 1.30pm'
ROOM = -276


class TimeLastWorkOrderTest(unittest.TestCase):
    def setUp(self):
        work.TestWorkOvernight.setUp(self)
        self.clock = patch('test_source_topics.datetime', wraps=datetime).start()
        self.db.set_route('276', ROOM)
        self.db.import_duty(POSTED.date(), ['276'], int(POSTED.timestamp()), 1,
                            int(POSTED.timestamp()))

    def post(self, text, mid, *, when=POSTED, chat=ROOM, **fields):
        self.clock.now.return_value = when
        booking.datetime.now.return_value = when
        self.host.dispatch(text, mid=mid, chat=chat, **fields)

    def target(self, **fields):
        return {'chat': {'id': ROOM, 'type': 'supergroup'}, 'message_id': 42,
                'date': int(POSTED.timestamp()), 'from': {'id': 9}, 'text': ORDER, **fields}

    def cancel(self, mid=61, **fields):
        self.post('CC', mid, **{'when': POSTED + timedelta(minutes=4),
                                'reply_to_message': self.target(), **fields})

    def test_native_order_has_two_hours_and_one_booking_after_replay(self):
        self.post(ORDER, 42)
        self.post(ORDER, 42)
        row, = self.db.upcoming('276', POSTED)
        self.assertEqual((row.start, row.end, row.amount), (START, START + timedelta(hours=2), '420'))
        self.assertEqual(self.db.available_codes(START + timedelta(minutes=119), 1), [])
        self.assertEqual(self.db.available_codes(START + timedelta(hours=2), 60), ['276'])
        self.assertEqual(self.db.overnight_orders(POSTED.date()), [])
        self.wire.assert_not_called()

        self.post('276 4pm 250', 44)
        self.cancel()
        remaining, = self.db.upcoming('276', POSTED)
        self.assertEqual(remaining.start.hour, 16)
        self.assertEqual(self.db.available_codes(START, 120), ['276'])
        self.assertIn('276', self.wire.call_args.args[1]['text'])
        self.assertNotIn('未释放', self.wire.call_args.args[1]['text'])

    def test_valid_anchored_work_repost_cancels_matching_sp_booking(self):
        self.post('276 1.30pm 420 2h', 16, chat=work.SOURCE)
        self.post(ORDER, 42)
        self.wire.assert_not_called()
        self.assertEqual(len(self.db.upcoming('276', POSTED)), 1)
        self.cancel()
        self.assertEqual(self.db.upcoming('276', POSTED), [])
        self.assertEqual(self.db.lookup(work.SOURCE, 16).state, 'cancelled')

    def test_unseen_original_cancelled_after_start_cannot_resurface_on_replay(self):
        self.cancel(when=START + timedelta(minutes=50))
        self.assertNotIn('未释放', self.wire.call_args.args[1]['text'])
        self.cancel(when=START + timedelta(minutes=50))
        self.post(ORDER, 42)
        self.post('/record', 63, owner=True, reply_to_message=self.target())
        self.assertEqual(self.db.upcoming('276', POSTED), [])
        self.post(ORDER, 64)
        replacement, = self.db.upcoming('276', POSTED)
        self.cancel(mid=68)
        self.assertEqual([r.id for r in self.db.upcoming('276', POSTED)], [replacement.id])

    def test_unseen_original_does_not_release_an_identical_unrelated_sp_order(self):
        self.post('276 1.30pm 420 2h', 17, chat=work.SOURCE)
        unrelated = self.db.lookup(work.SOURCE, 17)
        self.cancel()
        self.post(ORDER, 42)
        self.cancel(mid=62)
        self.assertEqual(self.db.get(unrelated.id).state, 'sent')
        self.assertEqual([r.id for r in self.db.upcoming('276', POSTED)], [unrelated.id])

    def test_questions_forwarded_messages_and_wrong_number_cannot_book(self):
        self.post(ORDER + '?', 2)
        self.post(ORDER, 3, forward_origin={'type': 'user'})
        self.post(ORDER, 4, **{'from': {'id': 51, 'is_bot': True}})
        self.post(ORDER, 5, chat=work.GROUP)
        self.assertEqual(self.db.upcoming('276', POSTED), [])

    def test_unregistered_code_in_275_room_names_both_codes_and_changes_no_booking(self):
        self.db.unbind('276')
        self.db.set_route('275', ROOM)
        self.post('275 4pm 250', 40)
        # A valid order in a different chat even has the same message ID and clock.
        self.post('T71 1.30pm 420 2h', 42, chat=work.GROUP)
        local = self.db.lookup(ROOM, 40)
        outside = self.db.lookup(work.GROUP, 42)
        self.wire.reset_mock()

        self.post(ORDER, 42)
        self.assertEqual(self.wire.call_count, 1)
        first = self.wire.call_args.args[1]
        self.assertEqual(first['chat_id'], ROOM)
        self.assertIn('275', first['text'])
        self.assertIn('276', first['text'])
        self.cancel()
        self.assertEqual(self.wire.call_count, 2)
        reply = self.wire.call_args.args[1]
        self.assertEqual(reply['chat_id'], ROOM)
        self.assertIn('275', reply['text'])
        self.assertIn('276', reply['text'])
        self.assertIsNone(self.db.lookup(ROOM, 42))
        self.assertEqual(self.db.upcoming('276', POSTED), [])
        self.assertEqual(self.db.upcoming('275', POSTED), [local])
        self.assertEqual(self.db.upcoming('T71', POSTED), [outside])

    def test_unregistered_number_cannot_release_275_at_the_same_time_and_price(self):
        self.db.unbind('276')
        self.db.set_route('275', ROOM)
        self.post('275 1.30pm 420 2h', 13)
        local = self.db.lookup(ROOM, 13)
        self.cancel()
        self.assertEqual(self.db.upcoming('275', POSTED), [local])
        self.assertIsNone(self.db.lookup(ROOM, 42))

    def test_invalid_copied_original_does_not_suppress_a_real_order(self):
        for mid, fields in enumerate((
            {'chat': {'id': work.GROUP}},
            {'forward_origin': {'type': 'user'}},
            {'from': {'id': 50, 'is_bot': True}},
            {'date': int(POSTED.timestamp()) + 1000},
            {'text': ORDER + '?'},
            {'text': ORDER.replace('276', '999')},
            {'is_topic_message': True, 'message_thread_id': 25},
        ), 50):
            self.cancel(mid=mid, reply_to_message=self.target(**fields))
        self.post(ORDER, 42)
        self.assertEqual(len(self.db.upcoming('276', POSTED)), 1)


if __name__ == '__main__':
    unittest.main()
