import csv
import io
import unittest
from datetime import timedelta
from types import SimpleNamespace

import sp_booking_plugin as booking
import test_work_overnight as work
from test_pair_overnight import ReverseDeliveryHost


class WorkRetimeTest(unittest.TestCase):
    original = work.TestWorkOvernight.original
    report = work.TestWorkOvernight.report

    def setUp(self):
        work.TestWorkOvernight.setUp(self)
        self.midnight = (work.NOW + timedelta(days=1)).replace(hour=0, minute=0)
        self.first_start = self.midnight - timedelta(hours=2)
        self.db.import_duty(work.NOW.date(), ['T71'], 100, 1, 100,
                            windows={'T71': (self.midnight - timedelta(hours=13),
                                             self.midnight + timedelta(hours=3))},
                            overnight={'T71': ('🇹🇭', True)})

    def reply(self, text, mid, parent, *, chat=work.GROUP, target_chat=None, **fields):
        target = {'chat': {'id': target_chat if target_chat is not None else chat},
                  'message_id': parent}
        self.original(text, mid=mid, chat=chat, reply_to_message=target, **fields)

    def test_two_arrival_replies_move_same_overnight_and_both_reports(self):
        self.original('T71 12h oc 10pm到\n100+20=120\nTest Venue', mid=10)
        row = self.db.lookup(work.GROUP, 10)
        # A compact original can have had its SP source subsequently verified.
        with self.db._write() as db:
            db.execute('UPDATE ovn_orders SET agent=? WHERE order_key=(SELECT order_key '
                       'FROM ovn_order_members WHERE booking_id=?)', ('Night Desk', row.id))

        entities = [{'type': 'text_mention', 'offset': 0, 'length': 5, 'user': {'id': 77}},
                    {'type': 'mention', 'offset': 6, 'length': 9}]
        first = 'Guest @desk_ops change 11.00pm reach'
        second = 'Guest @desk_ops 12.00am reach'
        self.reply(first, 20, 10, entities=entities)
        self.assertEqual(self.db.get(row.id).start, self.midnight - timedelta(hours=1))
        self.reply(second, 21, 20, entities=entities)
        self.reply(first, 20, 10, entities=entities)  # late redelivery
        self.reply(second, 21, 20, entities=entities)

        final = self.db.lookup(work.GROUP, 10)
        self.assertEqual((final.id, final.start, final.end, final.amount, final.state),
                         (row.id, self.midnight, self.midnight + timedelta(hours=12), '120', 'sent'))
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0], 1)
        self.assertEqual(self.translated[-4:], [first, second, first, second])
        stored, = self.report()
        self.assertEqual((stored.agent, stored.base, stored.supplement, stored.total),
                         ('Night Desk', 100, 20, 120))
        self.assertFalse(self.db.overnight_orders(self.midnight.date()))
        self.assertEqual(self.db.available_codes(self.first_start, 60), ['T71'])
        self.assertEqual(self.db.available_codes(self.midnight, 60), [])
        self.original('/ovnbook', mid=22, chat=81, chat_type='private', owner=True)
        payload = self.wire.call_args.args[1]
        self.assertIn('🇹🇭 T71 · Night Desk\n12am-12pm', payload['text'])
        self.assertIn('1 单 · 1 个编号 · RM120', payload['text'])
        copied = ''.join(btn['copy_text']['text'] for buttons in payload['reply_markup']['inline_keyboard']
                         for btn in buttons)
        rows = list(csv.reader(io.StringIO(copied), strict=True))
        self.assertEqual(rows[1], ['12am-12pm', 'Night Desk', '🇹🇭 T71',
                                   stored.service, '100+20=120'])
        self.assertEqual(rows[-1], ['合计', '1 单', '1 个编号', '', '120'])

    def test_ordinary_booking_collision_and_then_new_reply_after_release(self):
        self.original('T71 9pm 100 2h', mid=10)
        self.original('T71 12am 150', mid=11)
        original = self.db.lookup(work.GROUP, 10)
        blocker = self.db.lookup(work.GROUP, 11)
        change = '改到 11pm'
        self.reply(change, 20, 10)
        self.assertEqual(self.db.get(original.id), original)
        self.assertEqual(self.db.get(blocker.id), blocker)
        self.assertTrue(self.db.cancel(blocker.id))
        self.reply(change, 21, 10)
        updated = self.db.get(original.id)
        self.assertEqual((updated.start, updated.end, updated.amount),
                         (self.midnight - timedelta(hours=1), self.midnight + timedelta(hours=1), '100'))
        self.assertEqual(self.report(), [])

    def test_does_not_move_an_unrelated_or_cancelled_booking(self):
        self.original('T71 10pm 120 2h', mid=10)
        original = self.db.lookup(work.GROUP, 10)
        self.original('change 11pm reach', mid=11)
        self.reply('change 11pm reach?', 12, 10)
        self.reply('Can we change to 11pm?', 13, 10)
        self.reply('change 11pm reach', 14, 10, chat=work.SOURCE, target_chat=work.GROUP)
        self.reply('change 11pm reach', 15, 10, target_chat=work.SOURCE)
        self.reply('change 11pm reach', 16, 10, **{'from': {'id': 40, 'is_bot': True}})
        self.reply('change 11pm reach', 17, 99)
        self.assertEqual(self.db.get(original.id), original)
        self.assertTrue(self.db.cancel(original.id))
        self.reply('change 11pm reach', 18, 10)
        after = self.db.get(original.id)
        self.assertEqual((after.start, after.end, after.state),
                         (original.start, original.end, 'cancelled'))

    def test_following_query_in_same_update_batch_reads_changed_times(self):
        host = ReverseDeliveryHost()
        second_ledger = booking.install(host, 81)
        self.addCleanup(second_ledger.close)
        self.original('T71 12h oc 10pm到\n100+20=120\nTest Venue', mid=10)

        def update(mid, text, chat, **extra):
            private = chat == 81
            body = {'message_id': mid, 'text': text, 'date': int(work.NOW.timestamp()),
                    'from': {'id': 81 if private else 9},
                    'chat': {'id': chat, 'type': 'private' if private else 'supergroup'}, **extra}
            return SimpleNamespace(update_id=mid, message=SimpleNamespace(content_type='text', json=body))

        target = {'chat': {'id': work.GROUP}, 'message_id': 10}
        host.process_new_updates([update(20, '/ovnbook', 81),
                                  update(21, 'change 12am reach', work.GROUP, reply_to_message=target),
                                  update(22, '/ovnbook', 81)])
        reports = {payload['reply_parameters']['message_id']: payload['text']
                   for call in self.wire.call_args_list for payload in [call.args[1]]
                   if payload['chat_id'] == 81}
        self.assertNotIn(20, reports)
        self.assertIn('10pm-10am', host.snapshots[20])
        self.assertIn('12am-12pm', reports[22])

    def test_grouped_order_cannot_be_partly_retimed_if_one_member_is_busy(self):
        other_room = -29
        self.db.set_route('T72', other_room)
        self.original('Night Desk\nBook T71 T72 ovn 12hrs 9pm', mid=10)
        grouped, = self.report()
        self.assertEqual(grouped.codes, ('T71', 'T72'))
        self.original('T72 2028-02-11 11am 150', mid=12, chat=other_room)
        blocking = self.db.lookup(other_room, 12)
        self.assertIsNotNone(blocking)
        before = tuple(self.db._db.execute('SELECT id, starts, ends FROM bookings ORDER BY id'))
        self.reply('change 12am reach', 20, 10)
        after = tuple(self.db._db.execute('SELECT id, starts, ends FROM bookings ORDER BY id'))
        self.assertEqual(after, before)
        self.assertTrue(self.db.cancel(blocking.id))
        self.reply('change 12am reach', 21, 10)
        moved, = self.report()
        self.assertEqual((moved.codes, moved.start, moved.end),
                         (grouped.codes, int(self.midnight.timestamp()),
                          int((self.midnight + timedelta(hours=12)).timestamp())))
        self.assertEqual((moved.agent, moved.total), (grouped.agent, grouped.total))


if __name__ == '__main__':
    unittest.main()
