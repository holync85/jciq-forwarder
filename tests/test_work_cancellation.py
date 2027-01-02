import unittest
from datetime import timedelta

import test_work_overnight as work


class TestWorkCancellation(unittest.TestCase):
    setUp = work.TestWorkOvernight.setUp
    original = work.TestWorkOvernight.original
    report = work.TestWorkOvernight.report

    def cancel(self, original, mid, text='cc', chat=work.GROUP, original_chat=None, **fields):
        target = {'chat': {'id': original_chat if original_chat is not None else chat},
                  'message_id': original, 'text': '原始消息'}
        self.original(text, mid=mid, chat=chat, reply_to_message=target, **fields)

    def test_direct_ordinary_order_only_releases_its_original_booking(self):
        self.original('T71 12am 250', mid=2)
        self.original('T71 1am 250', mid=3)
        bid = self.db.lookup(work.GROUP, 2).id
        self.cancel(2, 10, ' Cc ', quote={'text': '12am'})
        self.assertIn('for T71 has been cancelled', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.translated[-1], ' Cc ')
        self.assertEqual(self.db.get(bid).state, 'cancelled')
        self.assertEqual(self.db.lookup(work.GROUP, 3).state, 'sent')
        self.original('T71 12am 250', mid=12)
        replacement = self.db.lookup(work.GROUP, 12)
        self.wire.reset_mock()
        self.cancel(2, 10, ' Cc ')
        self.wire.assert_not_called()
        self.cancel(2, 13, '取消')
        self.assertIn('no longer holds a time slot', self.wire.call_args.args[1]['text'])
        self.cancel(10, 14, '取消')  # replying to the cancellation itself
        self.assertIn('No time slot was released', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.db.get(replacement.id).state, 'sent')

    def test_release_overnight_by_source_restores_availability_and_detail(self):
        self.original(work.CONFIRMATION, mid=2)
        now = work.NOW.replace(hour=22, minute=0)
        shift = (work.NOW, (now + timedelta(days=1)).replace(hour=3))
        self.db.import_duty(now.date(), ['T71'], int(now.timestamp()), 1, int(now.timestamp()),
                            windows={'T71':shift}, overnight={'T71':('🇹🇭',True)})
        self.assertEqual(self.db.available_codes(now, 60), [])
        self.assertEqual(self.db.overnight_codes(now), [])
        self.assertEqual(len(self.report()), 1)
        self.cancel(2, 6, '取消')
        self.assertEqual(self.db.available_codes(now, 60), ['T71'])
        self.assertEqual(self.db.overnight_codes(now), [('T71','🇹🇭')])
        self.assertEqual(self.report(), [])

    def test_ignore_unsafe_messages_and_fail_closed_for_unrecognized_targets(self):
        self.original('T71 12am 250', mid=2)
        bid = self.db.lookup(work.GROUP, 2).id
        for args in ({'via_bot':{'id':4}}, {'sender_chat':{'id':work.GROUP}},
                     {'from':{'id':4,'is_bot':True}}, {'forward_origin':{'type':'user'}}, {'edited':True}):
            self.cancel(2, 20, **args)
        for text in ['cc #2', '请取消', '取消。', '/cc']:
            self.cancel(2, 20, text)
        self.wire.assert_not_called()
        self.original('cc', mid=25)
        self.wire.assert_called_once()
        self.assertEqual(self.wire.call_args.args[1]['chat_id'], 81)
        self.assertEqual(self.db.get(bid).state, 'sent')
        self.cancel(2, 30, original_chat=-90)
        self.assertIn('No time slot was released', self.wire.call_args.args[1]['text'])
        self.cancel(3, 31)
        self.assertIn('No time slot was released', self.wire.call_args.args[1]['text'])
        self.original('取消', mid=32, reply_to_message={'chat':{'id':work.GROUP},'message_id':19,
                      'text':f'预约 #{bid} · T71', 'from':{'is_bot':True}})
        self.assertEqual(self.db.get(bid).state, 'sent')
        self.db.set_route('T72', work.GROUP)
        self.db.set_route('T71', -29)
        self.cancel(2, 33)
        self.assertIn('No time slot was released', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.db.get(bid).state, 'sent')

    def test_quoted_dispatch_with_no_booking_never_proposes_another_slot(self):
        target = {'chat': {'id': work.GROUP}, 'message_id': 2,
                  'text': 'T71\nTest Hotel (Outcall)\n3.00am Send\n8H\n3S\nRM800+RM130=RM930'}
        self.original(target['text'], mid=2)
        self.original('Cc', mid=4, reply_to_message=target)
        self.original('T71 12am 250', mid=5)
        self.original('Cc', mid=6, reply_to_message=target)
        self.original('Cc', mid=6, reply_to_message=target)
        rows = self.db._db.execute(
            'SELECT mid,decision,proposed,quoted FROM cc_trials ORDER BY mid').fetchall()
        self.assertEqual([tuple(r) for r in rows],
                         [(4, 'review', None, None), (6, 'review', None, None)])
        self.assertEqual(self.db.lookup(work.GROUP, 5).state, 'sent')

    def test_confirmation_after_business_day_close_preserves_booking(self):
        self.original('T71 12am 250', mid=2)
        self.original('cc', mid=3)
        case, proposed = self.db._db.execute('SELECT rowid,proposed FROM cc_trials').fetchone()
        self.assertEqual(proposed, self.db.lookup(work.GROUP, 2).id)
        later = work.NOW + timedelta(days=1)
        self.assertIn('已变', self.db.resolve_cc_trial(case, proposed, later))
        self.assertEqual(self.db.get(proposed).state, 'sent')

    def test_unmatched_native_cc_with_shared_order_mirror_and_room_reply(self):
        for mid, quoted_text in enumerate(('T71 T72 3p 550 1h 10pm', 'T71 mirror rm260', 'R'), 20):
            target = {'chat': {'id': work.GROUP}, 'message_id': mid, 'text': quoted_text}
            for _ in range(2):
                self.original('Cc', mid=mid + 30, reply_to_message=target)
        rows = self.db._db.execute('SELECT decision, proposed FROM cc_trials ORDER BY mid')
        self.assertEqual([tuple(row) for row in rows], [('review', None)] * 3)

    def test_historic_sp_delivery_anchor_and_worker_receipt_both_remain_valid(self):
        self.original('T71 12am 250', mid=2, chat=work.SOURCE)
        row = self.db.lookup(work.SOURCE, 2)
        with self.db._write() as db:
            db.execute('UPDATE bookings SET target_message=321 WHERE id=?', (row.id,))
        self.original('T71 12am 250', mid=10)
        self.cancel(321, 700, 'cc')
        self.assertEqual(self.db.get(row.id).state, 'cancelled')
        self.cancel(10, 701, '取消')
        self.assertIn('no longer holds a time slot', self.wire.call_args.args[1]['text'])
        self.assertTrue(self.db.has_work_confirmation(work.GROUP, 10))

    def test_redelivery_of_legacy_sp_orders_never_sends_or_releases_them(self):
        for hour, state in ((20, 'held'), (21, 'sending'), (22, 'uncertain')):
            with self.subTest(state=state):
                start = work.NOW.replace(hour=hour, minute=0)
                row = self.db.reserve(work.SOURCE, hour, 'T71', start, 60, '250').booking
                if state != 'held':
                    self.assertTrue(self.db.claim(row.id))
                if state == 'uncertain':
                    self.assertTrue(self.db.mark_uncertain(row.id))
                self.original(f'T71 {hour}:00 250', mid=hour, chat=work.SOURCE)
                self.wire.assert_not_called()
                self.assertEqual([r.id for r in self.db.upcoming('T71', start)], [row.id])
                self.assertIsNone(self.db.get(row.id).target_message)

    def test_manual_grouped_order_partial_release_and_delivery_collision(self):
        start = int(work.NOW.timestamp())
        self.db.set_route('T72', -88)
        with self.db._write() as cn:
            cn.execute('INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?)',
                       ('fixture', work.NOW.date().isoformat(), 'Desk', 'manual', 'OVN 8H', 120, 0, 120))
            for code, dest, mid, price in [('T71',work.GROUP,10,'120'), ('T72',-88,11,'0')]:
                bid = cn.execute("INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,"
                                 "target_chat,target_message,state) VALUES(0,?,?,?,?,?,?,?,'sent')",
                                 (-mid,code,start,start+28800,price,dest,mid)).lastrowid
                cn.execute('INSERT INTO ovn_order_members VALUES(?,?)', (bid,'fixture'))
        self.cancel(10, 15)
        self.assertIn('The other codes on this booking are still reserved', self.wire.call_args.args[1]['text'])
        remaining, = self.report()
        self.assertEqual((remaining.codes,remaining.total,remaining.status), (('T72',),120,'部分取消'))
        self.original('T71 11pm 120', mid=20)
        with self.db._write() as cn:  # deliberately inconsistent legacy anchors must never select one
            cn.execute('UPDATE bookings SET target_message=10 WHERE source_chat=? AND source_message=20',(work.GROUP,))
        self.cancel(10, 21)
        self.assertIn('No time slot was released', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.db.lookup(work.GROUP,20).state,'sent')

    def test_unknown_reply_during_send_is_final_for_that_command_and_requires_new_reply(self):
        row = self.db.reserve(work.SOURCE,3,'T71',work.NOW,60,'10').booking
        self.assertTrue(self.db.claim(row.id))
        self.cancel(121, 200)
        self.assertIn('try again shortly', self.wire.call_args.args[1]['text'])
        self.assertTrue(self.db.mark_sent(row.id,121))
        self.cancel(121, 200)
        self.assertEqual(self.db.get(row.id).state, 'sent')
        self.cancel(121, 201)
        self.assertEqual(self.db.get(row.id).state, 'cancelled')

    def test_late_sp_delivery_cannot_reactivate_a_worker_cancelled_booking(self):
        start = (work.NOW + timedelta(days=1)).replace(hour=0,minute=0)
        row = self.db.reserve(work.SOURCE,5,'T71',start,60,'250').booking
        self.assertTrue(self.db.claim(row.id))
        self.original('T71 12am 250',mid=7)
        self.cancel(7, 9)
        self.assertFalse(self.db.mark_sent(row.id,50))
        self.assertFalse(self.db.mark_rejected(row.id))
        self.assertFalse(self.db.mark_uncertain(row.id))
        self.assertEqual(self.db.get(row.id).state, 'cancelled')
        self.cancel(50, 62)
        self.assertIn('no longer holds a time slot', self.wire.call_args.args[1]['text'])
