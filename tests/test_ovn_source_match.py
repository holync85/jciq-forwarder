import csv
import io
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import sp_booking_plugin as booking
import test_work_overnight as work
from test_source_topics import ContinueHandling, Host


DAY = work.NOW.date()
STAMP = int(work.NOW.timestamp())
SP_A, SP_B, GROUP, ROOM2 = -71, -72, work.GROUP, -29
COMPACT = 'T71 11pm 8h ic ovn 510'
OUTCALL = 'T71 12h oc 10pm到\n300+20=320\nSample Hall'


from test_pair_overnight import prepared_board


class UpdateHost(Host):
    def process_new_updates(self, updates):
        self.snapshots = {}
        for update in reversed(updates):
            msg = update.message or update.edited_message
            self.snapshots[msg.json["message_id"]] = prepared_board(msg)
            for predicate, handler in self.handlers if update.message else self.edits:
                if predicate(msg) and not isinstance(handler(msg), ContinueHandling):
                    break


class SourceMatchTest(unittest.TestCase):
    def setUp(self):
        work.TestWorkOvernight.setUp(self)
        self.host = UpdateHost()
        db = booking.install(self.host, owner_id=81)
        self.addCleanup(db.close)
        self.db.add_source(SP_A, topic=11)
        self.db.add_source(SP_B, topic=12)
        self.db.set_route('T72', ROOM2)
        start = work.NOW.replace(hour=11, minute=0)
        codes = ['T71', 'T72']
        self.db.import_duty(DAY, codes, STAMP, 1, STAMP,
                            windows=dict.fromkeys(codes, (start, start + timedelta(hours=16))),
                            overnight=dict.fromkeys(codes, ('🇹🇭', True)))
        self.serial = 0

    def update(self, text, chat, mid, *, topic=None, title=None, edited=False, **fields):
        self.serial += 1
        titles = {SP_A: '🌈🌈 North Desk', SP_B: 'South Desk', GROUP: 'Worker Room', ROOM2: 'Worker Room 2'}
        body = {'text': text, 'date': STAMP, 'message_id': mid,
                'from': {'id': 81 if chat == 81 else 912, 'first_name': 'Messenger'},
                'chat': {'id': chat, 'type': 'private' if chat == 81 else 'supergroup',
                         'is_forum': topic is not None, 'title': title or titles.get(chat, 'Unbound')},
                **fields}
        if topic is not None:
            body.update(message_thread_id=topic, is_topic_message=True)
        msg = SimpleNamespace(content_type='text', json=body)
        return SimpleNamespace(update_id=self.serial, message=None if edited else msg,
                               edited_message=msg if edited else None)

    def post(self, *args, **kwargs):
        self.host.process_new_updates([self.update(*args, **kwargs)])

    def book(self):
        self.post('/ovnbook', 81, 100+self.serial)
        return self.wire.call_args.args[1]

    def assert_source(self, source, *, slot='11pm-7am', codes='🇹🇭 T71', amount='510'):
        payload = self.book()
        self.assertIn(f"{codes.replace('+',' + ')} · {source}\n{slot}", payload['text'])
        copied = ''.join(b['copy_text']['text'] for row in payload['reply_markup']['inline_keyboard'] for b in row)
        rows = list(csv.reader(io.StringIO(copied), strict=True))
        self.assertEqual(rows[1][:3], [slot, source, codes])
        self.assertEqual(rows[1][4], amount)

    def test_sp_original_days_before_work_post_follows_booked_day(self):
        # The order is posted in advance and pins/edits can cross calendar days.
        text = '10/02 (Thursday)\nT71 ovn 8hrs 11pm 510'
        self.post(text, SP_A, 56, topic=11, date=STAMP-3*86400)
        self.assertEqual(self.db.overnight_orders(DAY), [])
        self.post(text, GROUP, 6)
        self.assert_source('North Desk')
        self.assertEqual(self.db._db.execute('SELECT count(*) FROM bookings').fetchone()[0], 1)

    def test_late_sp_original_links_to_original_time_after_worker_reschedules(self):
        self.post(OUTCALL, GROUP, 6)
        self.post('改到 12am', GROUP, 7, reply_to_message={'chat': {'id': GROUP}, 'message_id': 6})
        self.post(OUTCALL.replace('300+20', '280+40'), SP_B, 89, topic=12)
        self.post(OUTCALL.replace('Sample Hall', 'Second Hall'), SP_B, 90, topic=12)
        self.assert_source('未注明', slot='12am-12pm', amount='300+20=320')
        self.post(OUTCALL, SP_A, 91, topic=11)
        self.assert_source('North Desk', slot='12am-12pm', amount='300+20=320')
        self.post('cc', GROUP, 8, reply_to_message={'chat': {'id': GROUP}, 'message_id': 6})
        self.post(OUTCALL, SP_A, 92, topic=11)
        self.assertEqual(self.db.overnight_orders(DAY), [])

    def test_only_matching_terms_and_trusted_originals_count(self):
        self.post(COMPACT, GROUP, 6)
        for i, text in enumerate((COMPACT.replace('510', '520'), COMPACT.replace('8h', '12h'),
                                  COMPACT.replace('11pm', '12am'), COMPACT.replace('ic', 'oc'))):
            self.post(text, SP_A, 20+i, topic=11)
        self.post(COMPACT, SP_A, 24, topic=21)
        self.post(COMPACT, -84, 25, topic=11)
        self.post(COMPACT, SP_A, 26, topic=11, **{'from': {'id': 63, 'is_bot': True}})
        self.post(COMPACT, SP_A, 27, topic=11, forward_origin={'type': 'user'})
        self.post(COMPACT+'?', SP_A, 28, topic=11)
        self.assert_source('未注明')
        self.post(COMPACT, SP_A, 29, topic=11)
        self.assert_source('North Desk')

    def test_verified_passive_topic_observes_overnights_without_dispatching(self):
        passive = -301
        with self.db._write() as db:
            db.execute('INSERT INTO ovn_source_topics(chat,topic) VALUES(?,?)', (passive, 45))
        self.assertFalse(self.db.is_source(passive, 45))
        self.post(COMPACT, GROUP, 6)
        self.post(COMPACT, passive, 7, topic=46, title='West Desk')
        self.assert_source('未注明')
        self.wire.reset_mock()
        self.post('T72 10pm 400', passive, 8, topic=45, title='West Desk')
        self.post('T72 11pm 410 8h OVN', passive, 9, topic=45, title='West Desk')
        self.post(COMPACT, passive, 10, topic=45, title='West Desk')
        self.wire.assert_not_called()
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0], 1)
        self.assert_source('West Desk')

    def test_competing_chat_is_ambiguous_and_replayed_original_cannot_undo_edit(self):
        self.post(COMPACT, GROUP, 6)
        self.post(COMPACT, SP_A, 56, topic=11)
        self.post(COMPACT, SP_A, 58, topic=11)
        self.assert_source('North Desk')
        self.post(COMPACT, SP_B, 57, topic=12)
        self.assert_source('未注明')
        self.post('cancelled', SP_B, 57, topic=12, edited=True, edit_date=STAMP+60)
        self.post(COMPACT, SP_B, 57, topic=12)
        self.post(COMPACT, SP_B, 57, topic=12, edited=True, edit_date=STAMP+10)
        self.assert_source('North Desk')
        self.post(COMPACT, SP_B, 57, topic=12, edited=True, edit_date=STAMP+120)
        self.assert_source('未注明')

    def test_cancellation_reply_withdraws_only_that_sp_original(self):
        self.post(COMPACT, GROUP, 6)
        a = self.update(COMPACT, SP_A, 56, topic=11).message.json
        b = self.update(COMPACT, SP_B, 57, topic=12).message.json
        self.post(COMPACT, SP_A, 56, topic=11)
        self.post(COMPACT, SP_B, 57, topic=12)
        self.assert_source('未注明')
        self.db.add_source(SP_A, topic=21)
        self.post('cc', SP_B, 59, topic=12, reply_to_message=a)
        self.post('取消', SP_A, 60, topic=21, reply_to_message=a)
        self.post('cc', SP_A, 61, topic=11, reply_to_message=a, forward_origin={'type': 'user'})
        self.post('cc', SP_A, 62, topic=11)
        self.assert_source('未注明')
        self.post('cc', SP_A, 63, topic=11, reply_to_message=a)
        self.post(COMPACT, SP_A, 56, topic=11, edited=True, edit_date=STAMP+900)
        self.post(COMPACT, SP_A, 56, topic=11)
        self.assert_source('South Desk')
        self.post('取消', SP_B, 64, topic=12, reply_to_message=b)
        self.assert_source('未注明')
        self.assertEqual(self.db.lookup(GROUP, 6).state, 'sent')

    def test_verified_manual_source_has_priority_even_after_sp_edits(self):
        self.post(COMPACT, GROUP, 6)
        with self.db._write() as db:
            db.execute('UPDATE ovn_orders SET agent=? WHERE order_key=?', ('Verified Desk',f'work:{GROUP}:6'))
        self.post(COMPACT, SP_A, 20, topic=11)
        self.post(COMPACT, SP_B, 30, topic=12)
        self.assert_source('Verified Desk')

    def test_direct_sp_booking_keeps_source_when_work_group_adds_commercial_details(self):
        self.post('T71 11pm 510 8h OVN', SP_A, 12, topic=11, title='North Desk')
        self.post(COMPACT, GROUP, 6)
        self.post(COMPACT, SP_B, 30, topic=12)
        self.assert_source('North Desk')
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0], 1)

    def test_report_in_same_batch_sees_source_only_after_sp_message(self):
        self.post(COMPACT, GROUP, 6)
        updates = [self.update('/ovnbook', 81, 11),
                   self.update(COMPACT, SP_A, 20, topic=11),
                   self.update('/ovnbook', 81, 12)]
        self.host.process_new_updates(updates)
        reports = {p['reply_parameters']['message_id']: p['text']
                   for call in self.wire.call_args_list for p in [call.args[1]]
                   if p['chat_id'] == 81}
        self.assertNotIn(11, reports)
        self.assertIn('🇹🇭 T71 · 未注明', self.host.snapshots[11])
        self.assertIn('🇹🇭 T71 · North Desk', reports[12])

    def test_pending_grouped_order_matches_complete_member_set(self):
        text = 'Book T71 T72 ovn 12hrs 11pm'
        self.post(text, GROUP, 6)
        self.post('T71 ovn 12hrs 11pm 510', SP_B, 26, topic=12)
        self.assert_source('未注明', codes='🇹🇭 T71+🇹🇭 T72', slot='11pm-11am', amount='金额待补')
        self.post(text, SP_A, 25, topic=11)
        self.assert_source('North Desk', codes='🇹🇭 T71+🇹🇭 T72', slot='11pm-11am', amount='金额待补')

    def test_concurrent_observers_from_independent_connections_remain_ambiguous(self):
        self.post(COMPACT, GROUP, 6)
        order = booking.parse_compact_overnight(COMPACT, work.NOW)
        path = self.db._db.execute('PRAGMA database_list').fetchone()[2]
        barrier = Barrier(2)

        def observe(chat, topic, title):
            db = booking.Ledger(path)
            try:
                barrier.wait(timeout=5)
                db.observe_sp_overnight(chat, 22, topic, STAMP, title, order)
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(observe, SP_A, 11, 'North Desk'), pool.submit(observe, SP_B, 12, 'South Desk')]
            for task in tasks:
                task.result(timeout=10)
        self.assert_source('未注明')


if __name__ == '__main__':
    unittest.main()
