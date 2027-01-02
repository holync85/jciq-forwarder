import json
import os
import unittest
from unittest.mock import patch

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class LiveNowTest(unittest.TestCase):
    post = fixture.MirrorWaitTest.post

    def setUp(self):
        self.room = -204
        self.addCleanup(patch.stopall)
        patch.dict(fixture.ROOMS, {'275': self.room}).start()
        fixture.MirrorWaitTest.setUp(self)
        self.db.numeric_checkin_scopes = {('275', self.room, fixture.WORKER['id'])}
        self.boards = booking._LiveAvailabilityBoards(self.db, self.bot.tg, 81, 'testbot')

    def query(self, command, mid, result, topic=3, **fields):
        self.wire.return_value = {'message_id': result}
        self.host.dispatch(command, chat=-207, topic=topic, mid=mid, **fields)

    def edits(self, now):
        self.wire.reset_mock()
        self.boards.refresh(now)
        return [(payload['message_id'], payload['text']) for method, payload in
                (call.args for call in self.wire.call_args_list) if method == 'editMessageText']

    def check_room_boards(self, code, start_text, end_text, *, with_order):
        from test_source_topics import datetime as telegram_clock

        room = fixture.ROOMS[code]
        when = at(13, 2, 10)
        finished = at(13, 2, 40)
        if with_order:
            self.post(code, 10, f'{code} 1pm 250', at(12))
        self.post(code, 11, f'{code} 4pm 315', at(12, 1))
        booking.datetime.now.return_value = telegram_clock.now.return_value = at(12, 2)
        self.query('/now', 30, 401)
        self.query('/list ' + code, 31, 402)

        def report(text, mid, instant):
            telegram_clock.now.return_value = booking.datetime.now.return_value = instant
            self.db.availability_changed.clear()
            self.host.dispatch(text, chat=room, mid=mid, **{'from': fixture.WORKER})
            self.assertTrue(self.db.availability_changed.is_set())
            return dict(self.edits(instant))

        working = report(start_text, 20, when)
        self.assertIn('working', working[402])
        self.assertIn(code + '👉', working[401])
        free = report(end_text, 21, finished)
        self.assertEqual(booking._board_states([[401, free[401]]])[code], '有空')
        self.assertNotIn('working', free[402])
        self.assertRegex(free[402], r'1\.02(?:\.40)?pm-4pm  free')
        self.assertIn('4pm-5pm  booking', free[402])

    def test_relative_room_booking_refreshes_existing_boards_without_checkin(self):
        from test_source_topics import datetime as telegram_clock

        room = -1009000900
        with patch.dict(fixture.ROOMS, {'900': room}):
            self.db.set_route('900', room)
            sent = at(18, 32)
            self.db.import_duty(fixture.fixture.DAY, ['900'], int(sent.timestamp()), 2, int(sent.timestamp()))
            booking.datetime.now.return_value = telegram_clock.now.return_value = sent
            self.query('/now', 30, 401)
            self.query('/list 900', 31, 402)
            self.db.availability_changed.clear()
            order = '900 15min 250\n华人生客\ncash'
            msg = self.post('900', 32, order, sent)
            self.assertTrue(self.db.availability_changed.is_set())
            self.post('900', 33, 'Ok', sent, sender=fixture.WORKER, reply_to_message=msg)
            self.post('900', 32, order, sent)
            row, = self.db.upcoming('900', at(18, 34))
            self.assertEqual((row.start, row.end, row.amount), (at(18, 47), at(19, 47), '250'))
            changed = dict(self.edits(at(18, 34)))
            self.assertIn('900👉7:47pm', changed[401])
            self.assertIn('6.47pm-7.47pm  booking', changed[402])
            self.assertNotIn('working', changed[402])

    def test_eta_reconciler_repairs_unbooked_intake_and_updates_existing_boards(self):
        from test_source_topics import datetime as telegram_clock

        room = -251
        self.db.set_route('251', room)
        sent = at(18, 36)
        self.db.import_duty(fixture.fixture.DAY, ['251'], int(sent.timestamp()), 2, int(sent.timestamp()))
        booking.datetime.now.return_value = telegram_clock.now.return_value = sent
        self.query('/now', 30, 401)
        self.query('/list 251', 31, 402)
        msg = dict(chat={'id': room, 'type': 'group'}, message_id=32, date=int(sent.timestamp()),
                   text='251 1shot rm270 15min', **{'from': fixture.SOURCE})
        self.db.track_order_input(msg)
        after = at(18, 42)
        changed = dict(self.edits(after))
        self.assertIn('251👉7:51pm', changed[401])
        self.assertIn('6.51pm-7.51pm  booking', changed[402])
        self.edits(after)
        self.assertEqual(len(self.db.upcoming('251', after)), 1)

        unknown = dict(msg, message_id=33, text='251 rm270 1shot timing unclear')
        self.db.track_order_input(unknown)
        self.edits(after)
        notices = [c.args[1]['text'] for c in self.wire.call_args_list if c.args[0]=='sendMessage']
        self.assertTrue(any(unknown['text'] in text for text in notices))
        self.edits(after)
        self.assertFalse(any(c.args[0]=='sendMessage' for c in self.wire.call_args_list))
        self.assertEqual(len(self.db.upcoming('251', after)), 1)

    def test_unquoted_checkout_for_booked_room(self):
        self.check_room_boards('263', 'In', 'Out', with_order=True)

    def test_numbered_checkout_for_plain_unmatched_in(self):
        self.check_room_boards('283', 'In', 'Out 1', with_order=False)

    def test_plain_checkout_closes_checked_in_extension_and_outcall(self):
        self.post('263', 10, 'extend 6h', at(12))
        self.post('283', 10, '283 2h2s\n司机收420+80', at(12))
        self.post('283', 11, '现在出发', at(12, 10))
        for code in ('263', '283'):
            with self.subTest(code=code):
                self.post(code, 12, 'In', at(13), sender=fixture.WORKER)
                booking, = self.db.upcoming(code, at(13))
                self.assertGreater(booking.end, at(14))
                self.post(code, 13, 'Out', at(13, 15), sender=fixture.WORKER)
                self.assertEqual(self.db.get(booking.id).end, at(13, 15))

    def test_upgrade_resumes_latest_list_for_each_queried_code(self):
        booking.datetime.now.return_value = at(13)
        self.query('/list 263', 30, 401)
        self.query('/list 275', 31, 402)
        with self.db._write() as db:
            db.execute("DELETE FROM live_availability WHERE kind='list:263'")
            db.execute("UPDATE live_availability SET kind='list' WHERE kind='list:275'")
            db.execute("UPDATE availability_board_history SET kind='list' WHERE kind LIKE 'list:%'")
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.boards = booking._LiveAvailabilityBoards(reopened, self.bot.tg, 81, 'testbot')
        self.post('263', 20, 'In', at(13, 2), sender=fixture.WORKER)
        changed = dict(self.edits(at(13, 2)))
        self.assertIn('working', changed[401])
        self.assertNotIn('working', changed[402])

    def test_midnight_no_show_releases_at_deadline_and_survives_restart(self):
        self.post('275', 40, '275 1am 315', at(23,48))
        item, = self.db.upcoming('275',at(23))
        self.boards.refresh(at(25,14,59))
        self.assertEqual(self.db.get(item.id).state,'sent')
        self.boards.refresh(at(25,15))
        self.assertEqual(self.db.get(item.id).state,'cancelled')
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.release_no_shows(at(25,31)),0)
        row, = reopened._db.execute("SELECT booking_id,deadline FROM no_show_releases")
        self.assertEqual(tuple(row),(item.id,int(at(25,15).timestamp())))
        self.assertIn('275',reopened.available_codes(at(25,31),60))

    def test_retime_restarts_grace_and_checkin_ends_it(self):
        order = self.post('275', 30, '275 1pm 315', at(12))
        self.post('275',31,'Change 2pm',at(13,12),reply_to_message=order)
        item, = self.db.upcoming('275',at(12))
        self.assertEqual(self.db.release_no_shows(at(14,14)),0)
        self.post('275',32,'W:3/315',at(14,14),sender=fixture.WORKER)
        self.assertEqual(self.db.release_no_shows(at(14,40)),0)
        self.assertEqual(self.db.get(item.id).end,at(15,14))

    def test_itemized_receipt_confirms_only_its_overnight_order(self):
        self.db.add_source(fixture.fixture.DESK)
        text = '9pm - 12hrs4s\n263 - 1050\n283 - 1050\nDrivefee - 80\nTotal - 2180\nNorth Tower'
        self.bot.observe_work_order(dict(chat=dict(id=fixture.fixture.DESK,type='supergroup',title='Test desk'),
                                         message_id=10,date=int(at(16).timestamp()),text=text,
                                         **{'from':fixture.SOURCE}))
        self.post('263',11,text,at(16))
        self.post('275',12,'275 9pm 250',at(17))
        day = fixture.fixture.DAY
        receipt = f'{day.day}/{day.month}\n283 263 in\n1050+1050+80\nBank 2180'
        self.post('263',21,receipt,at(21,9))
        self.assertEqual(self.db.release_no_shows(at(21,15)),1)
        current, = self.db.overnight_orders(day)
        self.assertCountEqual(current.codes,['263','283'])

    def test_latest_original_in_each_topic_updates_on_checkin_checkout_and_restart(self):
        self.query('/now', 10, 101)
        self.query('/now', 11, 102)
        self.query('/now 2h', 12, 103, topic=4)
        self.query('/times 1pm', 13, 104)
        self.post('275', 20, '1/250', at(13, 4, 37), sender=fixture.WORKER)
        self.assertTrue(self.db.availability_changed.is_set())
        changed = self.edits(at(13, 4, 40))
        self.assertCountEqual([mid for mid, _ in changed], [102, 103, 104])
        for _, text in changed:
            self.assertIn('275👉2:04pm', text)
            self.assertNotIn('核对', text)
        self.assertEqual(self.edits(at(13, 5)), [])
        self.post('275', 21, 'Out 1', at(13, 20, 42), sender=fixture.WORKER)
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.boards = booking._LiveAvailabilityBoards(reopened, self.bot.tg, 81, 'testbot')
        actual = dict(self.edits(at(13, 20, 45)))
        for mid in (102, 103):
            self.assertIn('/275/', actual[mid])
        self.assertIn('Times 1pm', actual[104])
        self.assertNotIn('275👉2:04pm', actual[104])
        self.assertEqual(self.wire.call_count, 3)
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))

    def test_named_checkin_and_checkout_update_both_private_now_replies(self):
        order = self.post('275', 20, '275 315pm 6h750', at(14,23))
        self.post('275', 21, 'in 275 6h3s', at(15,14), sender=fixture.WORKER,
                  reply_to_message=order)
        at_query = at(15,24)
        schedule = self.bot.board_pages({'chat': {'id': 81, 'type': 'private'},
                                         'message_id': 40, 'date': int(at_query.timestamp())}, 'list', '275')
        self.assertIn('3.24pm-9.15pm  working', schedule[0])
        self.assertEqual(self.db.release_no_shows(at(15,32)), 0)
        for mid, delivered in ((41,101),(42,102)):
            self.wire.return_value = {'message_id': delivered}
            self.boards.publish({'chat': {'id': 81, 'type': 'private'}, 'message_id': mid},
                                'now', '', ['Now scan pending'])
        self.edits(at(15,32))
        self.post('275', 22, 'Out 1 #b', at(15,33), sender=fixture.WORKER)
        pages = dict(self.edits(at(15,33)))
        self.assertEqual(set(pages), {101,102})
        for text in pages.values():
            self.assertIn('275',text)
            self.assertNotIn('275👉',text)

    def test_latest_times_and_list_keep_parameters_through_restart(self):
        booking.datetime.now.return_value = at(13)
        self.query('/times 6pm', 1, 101)
        self.query('/times 8.45 pm 2h', 2, 102)
        self.query('/list 263', 3, 103)
        self.query('/list 275', 4, 104)
        self.query('/list UNKNOWN', 5, 105)
        self.query('/times 4am', 6, 106)
        self.post('275', 20, '275 9.30pm 250', at(14))
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.boards = booking._LiveAvailabilityBoards(reopened, self.bot.tg, 81, 'testbot')
        changed = dict(self.edits(at(14)))
        self.assertEqual(set(changed), {102, 103, 104})
        self.assertIn('263', changed[103].splitlines()[0])
        self.assertIn('Times 8.45pm · 2h', changed[102])
        self.assertIn('275👉', changed[102])
        self.assertIn('275', changed[104].splitlines()[0])
        self.assertIn('9.30pm-10.30pm  booking', changed[104])
        self.assertEqual(self.edits(at(14)), [])
        order, = self.db.upcoming('275', at(14))
        self.db.cancel(order.id)
        changed = dict(self.edits(at(14)))
        self.assertIn('/275/', changed[102])
        self.assertNotIn('booking', changed[104])

    def test_after_midnight_times_preserves_default_vs_explicit_duration(self):
        self.query('/times 2.45am', 1, 101)
        self.query('/times 2.45am 1h', 2, 102, topic=4)
        rows = self.db._db.execute("SELECT duration FROM live_availability WHERE kind='times' ORDER BY topic")
        self.assertEqual([row[0] for row in rows], ['02:45', '02:45 60min'])
        self.assertEqual(self.edits(at(25)), [])

    def test_checkout_respects_next_booking_and_each_query_duration(self):
        self.query('/now', 10, 101)
        self.query('/now 2h', 12, 102, topic=4)
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        self.edits(at(13))
        self.post('275', 21, '275 2.45pm 350', at(13, 10))
        self.post('275', 22, 'Out 1', at(13, 12), sender=fixture.WORKER)
        actual = dict(self.edits(at(13, 12)))
        self.assertIn('/275/', actual[101])
        self.assertIn('275👉', actual[102])
        self.assertIn('275👉', dict(self.edits(at(13, 46)))[101])

    def test_upgrade_can_adopt_bots_own_old_board_without_new_reply(self):
        previous = {'message_id': 112, 'chat': {'id': -207, 'type': 'supergroup'},
                    'from': {'is_bot': True, 'username': 'TestBot'}, 'text': 'Now\nOld',
                    'is_topic_message': True, 'message_thread_id': 3}
        self.query('更新', 120, 999, reply_to_message=previous)
        method, payload = self.wire.call_args.args
        self.assertEqual((method, payload['message_id']), ('editMessageText', 112))
        self.assertNotEqual(payload['text'], previous['text'])

    def test_timestamp_and_history_track_each_confirmed_status_change(self):
        booking.datetime.now.return_value = at(13,3,5)
        self.query('/now', 10, 101)
        self.assertTrue(self.wire.call_args.args[1]['text'].endswith('1:03:05pm（马来西亚时间）'))
        self.post('275', 20, '1/250', at(13,4,37), sender=fixture.WORKER)
        booking.datetime.now.return_value = at(13,4,41)
        edited, = self.edits(at(13,4,41))
        self.assertTrue(edited[1].endswith('1:04:41pm（马来西亚时间）'))
        self.assertEqual(self.edits(at(13,5)), [])
        self.post('275', 21, 'Out 1', at(13,20,42), sender=fixture.WORKER)
        booking.datetime.now.return_value = at(13,20,43)
        self.edits(at(13,20,43))
        rows = self.db._db.execute("""SELECT h.*,c.old_state,c.new_state FROM availability_board_changes c
                                  JOIN availability_board_history h ON h.id=c.event WHERE code='275' ORDER BY h.id""").fetchall()
        self.assertEqual([(r['old_state'],r['new_state']) for r in rows],
                         [(None,'有空'),('有空','最早 2:04pm'),('最早 2:04pm','有空')])
        self.assertEqual(rows[1]['after_pages'],rows[2]['before_pages'])
        self.assertEqual(rows[-1]['stamp'],int(at(13,20,43).timestamp()))
        self.assertEqual(rows[-1]['mid'],101)

    def test_old_board_gets_one_baseline_stamp_and_no_false_worker_change(self):
        self.query('/now',10,101)
        row = self.db._db.execute("SELECT pages FROM live_availability").fetchone()
        pages = json.loads(row[0])
        pages[0][1] = booking._BOARD_FOOTER.sub('',pages[0][1])
        self.db._db.execute("UPDATE live_availability SET pages=?",(json.dumps(pages),))
        self.assertEqual(len(self.edits(fixture.fixture.CLOCK)),1)
        self.assertEqual(self.edits(fixture.fixture.CLOCK),[])
        event=self.db._db.execute("SELECT max(id) FROM availability_board_history").fetchone()[0]
        self.assertFalse(self.db._db.execute("SELECT 1 FROM availability_board_changes WHERE event=?",(event,)).fetchone())

    def test_uncertain_edit_reuses_exact_timestamp_and_logs_only_once(self):
        self.query('/ovn',10,101)
        self.post('275',20,'1/250',at(13,4),sender=fixture.WORKER)
        self.wire.side_effect = booking.SendUncertain('timeout')
        self.edits(at(13,4))
        pending = self.db._db.execute("SELECT * FROM availability_board_history WHERE status='pending'").fetchone()
        self.assertIsNotNone(pending)
        self.wire.side_effect = None
        booking.datetime.now.return_value = at(13,5)
        self.boards = booking._LiveAvailabilityBoards(self.db,self.bot.tg,81,'testbot')
        self.assertEqual(self.edits(at(13,5)),[(101,pending['proposed_text'])])
        row=self.db._db.execute("SELECT * FROM availability_board_history WHERE id=?",(pending['id'],)).fetchone()
        self.assertEqual((row['status'],row['confirmed_at']),('confirmed',int(at(13,5).timestamp())))

    def test_index_understands_named_workers_mixed_flags_and_mirror(self):
        page = 'Ovn list\n🇲🇾🇹🇭 251/MM\n🇹🇭 950👉5:03pm\n\nMirror 等待\n国旗未注明 A1/A10'
        self.assertEqual(booking._board_states([[1,booking._stamp_board(page,at(13))]]),
                         {'251':'有空','MM':'有空','950':'最早 5:03pm','A1':'Mirror 等待','A10':'Mirror 等待'})

    def test_rate_limit_does_not_lose_update(self):
        self.query('/now', 10, 101)
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        booking.datetime.now.return_value = at(13)
        self.wire.side_effect = booking.SendRejected('rate limited', 429, 3)
        self.assertEqual(len(self.edits(at(13))), 1)
        self.wire.side_effect = None
        self.assertEqual(self.edits(at(13, 0, 2)), [])
        self.assertEqual(len(self.edits(at(13, 0, 4))), 1)

    def test_missing_list_republishes_only_its_page_and_updates_the_new_message(self):
        self.query('/list 275', 10, 101)
        self.post('275', 20, 'In', at(13), sender=fixture.WORKER)
        def deliver(method, payload):
            if method == 'editMessageText' and payload['message_id'] == 101:
                return booking.Telegram._decode(method,400,b'{"ok":false,"error_code":400,"description":"Bad Request: message to edit not found"}')
            return {'message_id': 102}
        self.wire.side_effect = deliver
        self.edits(at(13))
        sent = [p for method,p in (c.args for c in self.wire.call_args_list) if method=='sendMessage']
        self.assertEqual(len(sent),1)
        self.assertEqual((sent[0]['chat_id'],sent[0]['message_thread_id'],sent[0]['reply_parameters']['message_id']),(-207,3,10))
        self.assertIn('working',sent[0]['text'])
        self.post('275',21,'Out',at(13,10),sender=fixture.WORKER)
        edits = self.edits(at(13,10))
        self.assertEqual([mid for mid,_ in edits],[102])
        self.assertNotIn('working',edits[0][1])
        self.wire.side_effect = booking.BoardMessageMissing('gone again',400)
        self.edits(at(13,11))
        self.assertFalse(any(c.args[0]=='sendMessage' and c.args[1]['chat_id']==-207
                             for c in self.wire.call_args_list))

    def test_lost_replacement_receipt_does_not_send_again_on_restart(self):
        self.query('/list 275',10,101)
        self.post('275',20,'In',at(13),sender=fixture.WORKER)
        self.wire.side_effect = [booking.BoardMessageMissing('gone',400),booking.SendUncertain('timeout')]
        self.edits(at(13))
        self.boards = booking._LiveAvailabilityBoards(self.db,self.bot.tg,81,'testbot')
        self.wire.side_effect = booking.BoardMessageMissing('gone',400)
        self.edits(at(13,1))
        sends = [p for method,p in (c.args for c in self.wire.call_args_list) if method=='sendMessage' and p.get('message_thread_id')==3]
        self.assertEqual(sends,[])

    def test_ordered_receiver_edits_without_another_query(self):
        import threading
        from types import SimpleNamespace
        from test_source_topics import Host, ContinueHandling
        host = Host()
        published, edited, finished = threading.Event(), threading.Event(), threading.Event()
        captured = []

        def telegram(method, payload):
            if method == 'sendMessage' and payload['text'].startswith('Now'):
                published.set()
                return {'message_id': 701}
            if method == 'editMessageText':
                captured.append(payload)
                edited.set()
            return {'message_id': 702}

        def dispatch(updates):
            for update in updates:
                for predicate, handler in host.handlers:
                    if predicate(update.message) and not isinstance(handler(update.message), ContinueHandling):
                        break

        def receive(chat, mid, text):
            message = {'chat': {'id': chat, 'type': 'supergroup'}, 'message_id': mid,
                       'date': int(at(13).timestamp()), 'from': fixture.WORKER, 'text': text}
            host.process_new_updates([SimpleNamespace(update_id=mid, message=SimpleNamespace(json=message))])

        booking.datetime.now.return_value = at(13)
        host.process_new_updates = dispatch
        host.infinity_polling = lambda: finished.wait(5)
        self.wire.side_effect = telegram
        db = booking.install(host, 81)
        db.numeric_checkin_scopes = self.db.numeric_checkin_scopes
        polling = threading.Thread(target=host.infinity_polling)
        polling.start()
        try:
            receive(-207, 10, '/now')
            self.assertTrue(published.is_set())
            receive(self.room, 11, '1/250')
            self.assertTrue(edited.wait(3))
            self.assertEqual((captured[-1]['chat_id'], captured[-1]['message_id']), (-207, 701))
            self.assertIn('275👉2pm', captured[-1]['text'])
            edited.clear()
            receive(self.room, 12, 'Out 1')
            self.assertTrue(edited.wait(3))
            self.assertIn('/275/', captured[-1]['text'])
        finally:
            finished.set()
            polling.join(4)
            db.close()

    def test_now_and_ovn_follow_today_roster_and_work_messages(self):
        self.query('/now', 10, 101)
        self.query('/ovn', 11, 102)
        self.db.set_route('999', -999)
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        started = dict(self.edits(at(13)))
        self.assertEqual(set(started), {101, 102})
        self.assertTrue(started[102].startswith('Ovn list\n'))
        for page in started.values():
            self.assertIn('275👉2pm', page)
            self.assertNotIn('999', page)
        self.post('275', 21, '275 6pm 350', at(13, 5))
        booked = dict(self.edits(at(13, 5)))
        self.assertEqual(set(booked), {102})
        self.assertIn('275👉7pm', booked[102])
        self.post('275', 22, 'Out 1', at(13, 10), sender=fixture.WORKER)
        released = dict(self.edits(at(13, 10)))
        self.assertEqual(set(released), {101})
        self.assertIn('/275/', released[101])
        self.db.set_duty(fixture.fixture.DAY, ['222'])
        reduced = dict(self.edits(at(13, 11)))
        for mid in (101, 102):
            self.assertIn('222', reduced[mid])
            self.assertNotIn('275', reduced[mid])
        self.assertEqual(len(reduced), self.wire.call_count)

    def test_private_and_group_refresh_do_not_share_review_notes(self):
        for chat, chat_type, mid in ((-207, 'supergroup', 101), (81, 'private', 201)):
            for i, cmd in enumerate(('/now', '/ovn')):
                self.wire.return_value = {'message_id': mid+i}
                self.host.dispatch(cmd, chat=chat, chat_type=chat_type, forum=False,
                                   mid=10+i, **{'from': {'id': 81}})
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        texts = dict(self.edits(at(13)))
        self.assertEqual(set(texts), {101,102,201,202})
        for mid, text in texts.items():
            self.assertIn('275👉2pm', text)
            self.assertNotIn('待核对', text)
        self.assertEqual(self.wire.call_count, 4)

    def test_previous_now_subscription_migrates_and_remains_independent(self):
        import json
        import sqlite3
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'old.db'
            with sqlite3.connect(path) as sql:
                sql.execute('CREATE TABLE live_now(chat,topic,command_mid,duration,pages,PRIMARY KEY(chat,topic))')
                sql.execute('INSERT INTO live_now VALUES(-207,3,10,?,?)', ('2h', json.dumps([[101,'Now']])))
            for _ in range(2):
                db = booking.Ledger(path)
                try:
                    rows = db._db.execute('SELECT chat,topic,kind,command_mid,duration,pages,private FROM live_availability')
                    self.assertEqual([tuple(r) for r in rows], [(-207,3,'now',10,'2h',json.dumps([[101,'Now']]),0)])
                finally:
                    db.close()
