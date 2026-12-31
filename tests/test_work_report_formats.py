import unittest

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class WorkReportFormatsTest(unittest.TestCase):
    setUp = fixture.MirrorWaitTest.setUp
    post = fixture.MirrorWaitTest.post

    def test_job_ranges_lists_and_action_positions_reach_the_same_ledger(self):
        # Synthetic job numbers and amounts are independent of any production room.
        for text, expected in [
                ('W:6,7,8/615', 'in6.7.8/615'), ('Fn6.7.8/615', 'out6.7.8/615'),
                ('F:6,7,8_615', 'out6.7.8/615'), ('W/6/215', 'in6/215'),
                ('In6-8/615#b', 'in6.7.8/615'), ('In 6.7.8/615', 'in6.7.8/615'),
                ('6,7,8 in 615', 'in6.7.8/615'), ('6out215/B', 'out6/215'),
                ('6IN/215/B', 'in6/215'), ('in6.3p/415', 'in6/415'),
                ('in6/215 %bank', 'in6/215')]:
            with self.subTest(text=text):
                self.assertEqual(booking._historical_work_signal(text), (expected,None))
        for ignored in ('wait 6/215', 'start work 2pm', 'in room?', '6/215',
                        'in 6-2/215', 'W:6/215?', 'fyi:6/215', 'in7/215 48h'):
            self.assertIsNone(booking._historical_work_signal(ignored))

    def test_unknown_source_keeps_explicit_duration_then_own_checkout_releases(self):
        checkin = self.post('263', 10, 'In 6.7 615 2 hours', at(12, 10))
        self.post('263', 11, 'F:6,7/615', at(12, 40), sender=fixture.WORKER)
        self.assertNotIn('263', self.db.available_codes(at(13, 50), 60))
        self.assertIn('263', self.db.available_codes(at(14, 10), 60))
        self.post('263', 12, 'Fn6.7/615', at(13, 26))
        self.bot.handle(checkin)
        self.assertIn('263', self.db.available_codes(at(13, 26), 60))
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))

    def test_recognized_range_uses_existing_reservation_duration(self):
        self.post('263', 10, 'Booking 263 at 1pm RM615 2hrs', at(12))
        self.post('263', 11, 'W:6,7/615', at(13, 8))
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start,row.end), (at(13, 8),at(15, 8)))
        self.post('263', 12, 'F:6,7/615', at(14))
        self.assertEqual(self.db.get(row.id).end, at(14))

    def test_split_package_and_slash_duration_keep_one_checked_in_booking(self):
        self.post('263', 10, '263 11.30 2hr ok?', at(11, 11))
        self.assertFalse(self.db.upcoming('263', at(11)))
        self.post('263', 11, '263 11.30\n2h 500', at(11, 12))
        self.post('263', 12, 'In1,2 /2hr', at(11, 32), sender=fixture.WORKER)
        self.db.release_no_shows(at(11, 50))
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start, row.end, row.amount), (at(11, 32), at(13, 32), '500'))
        self.post('263', 13, 'Out1,2', at(13, 15), sender=fixture.WORKER)
        self.assertEqual(self.db.get(row.id).end, at(13, 15))

    def test_price_after_bare_in_matches_by_amount(self):
        self.post('263', 10, 'Booking 263 at 1pm RM715 2hrs', at(12))
        self.post('263', 11, 'in 715', at(13, 6))
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start,row.end,row.amount), (at(13, 6),at(15, 6),'715'))

    def test_group_source_bot_forward_and_edit_never_start_or_finish_a_job(self):
        self.post(None, 10, 'W:7/615', at(12))
        self.post('263', 11, '7in615/B', at(12), forward_origin={'type':'user'})
        self.post('263', 12, 'W:7/615', at(12), sender={'id':4,'is_bot':True})
        self.post('263', 13, 'W:7/615', at(12), edit_date=1)
        self.assertIn('263', self.db.available_codes(at(12, 1), 60))

    def test_private_numeric_checkin_requires_matching_room_sender_and_binding(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        room = fixture.ROOMS['263']
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'scopes.json'
            self.assertFalse(booking._load_numeric_checkin_scopes(path))
            path.write_text(json.dumps([dict(code="263", chat=str(room), sender=str(fixture.WORKER['id']))]))
            self.db.numeric_checkin_scopes = booking._load_numeric_checkin_scopes(path)
        self.post('263', 10, '1/345/Tf', at(12), sender=fixture.SOURCE)
        self.post('222', 11, '1/345/Tf', at(12), sender=fixture.WORKER)
        self.post('263', 12, '1/345/Tf', at(12), sender=fixture.WORKER, forward_origin={'type':'user'})
        self.post('263', 13, '1/345/Tf', at(12), sender=fixture.WORKER, edit_date=1)
        self.assertTrue({'222','263'}.issubset(self.db.available_codes(at(12),60)))
        for mid, text in enumerate(('1/345/Tf','2/345tf','3/345'), 20):
            self.post('263', mid, text, at(13, mid), sender=fixture.WORKER)
            case = self.db._db.execute("SELECT hold_ends FROM work_order_reviews WHERE automatic_outcome='checkin_hold' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(case['hold_ends'],int(at(14,mid).timestamp()))
        self.post('263', 30, 'Out 3', at(13, 50), sender=fixture.WORKER)
        self.assertEqual(self.db._db.execute("SELECT hold_ends FROM work_order_reviews WHERE automatic_outcome='checkin_hold' ORDER BY id DESC LIMIT 1").fetchone()['hold_ends'],int(at(13,50).timestamp()))

    def test_wrong_code_cannot_use_private_numeric_format(self):
        self.db.numeric_checkin_scopes = {('222', fixture.ROOMS['263'], fixture.WORKER['id'])}
        self.post('263', 10, '1/345', at(12), sender=fixture.WORKER)
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))

    def test_session_price_order_and_replied_time_change_match_early_checkin(self):
        original = self.post('263', 41, '263 4.45pm\n1s 315', at(16, 10))
        item, = self.db.upcoming('263', at(16))
        self.assertEqual((item.start, item.end), (at(16,45), at(17,45)))
        self.post('263', 42, 'Change 5pm l', at(16, 36), reply_to_message=original)
        self.assertEqual(self.db.get(item.id).start, at(17))
        self.post('263', 43, 'In2/315', at(16,52), sender=fixture.WORKER)
        current, = self.db.upcoming('263', at(16))
        self.assertEqual((current.id, current.start, current.end), (item.id, at(16,52), at(17,52)))
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))
        self.post('263', 44, 'Out 2', at(17,20), sender=fixture.WORKER)
        self.assertEqual(self.db.get(item.id).end, at(17,20))

    def test_edited_overnight_and_native_change_reply_update_one_record(self):
        room = fixture.ROOMS['263']
        original = self.post('263', 31, '263 OVN 8hrs 11pm 800', at(12,28))
        first, = self.db.upcoming('263',at(12))
        day = fixture.fixture.DAY
        text = f'{day:%d/%m/%Y} (Thursday)\n263 12hrs 9pm 1000'
        edited = dict(original,text=text,edit_date=int(at(13,30).timestamp()),_update_id=10)
        self.bot.on_edit(edited)
        self.assertEqual(self.db.get(first.id).amount,'1000')
        self.assertEqual(self.db.get(first.id).start,at(21))
        self.post('263', 35, 'Change 12hrs 9pm 1000', at(13,31), reply_to_message=edited)
        row, = self.db.overnight_orders(day)
        self.assertEqual((row.service,str(row.total),row.end),('OVN 12H','1000',int(at(33).timestamp())))
        self.bot.on_edit(dict(edited,text='263 OVN 8h 11pm 800'))
        self.assertEqual(self.db.lookup(room,31).amount,'1000')
        self.assertEqual(len(self.db.upcoming('263',at(12))),1)

    def test_latest_same_second_edit_wins_and_conflict_keeps_previous_slot(self):
        order = self.post('263', 31, '263 8pm 250', at(12))
        bid = self.db.lookup(order['chat']['id'],31).id
        for seq,price in [(10,270),(11,300),(10,270)]:
            self.bot.on_edit(dict(order,text=f'263 8pm {price}',edit_date=int(at(13).timestamp()),_update_id=seq))
        self.assertEqual(self.db.get(bid).amount,'300')
        self.post('263',33,'263 9pm 250',at(13,30))
        self.bot.on_edit(dict(order,text='263 8pm 500 2h',edit_date=int(at(14).timestamp())))
        self.assertEqual((self.db.get(bid).amount,self.db.get(bid).end),('300',at(21)))
        self.bot.on_edit(dict(order,text='cc',edit_date=int(at(14,3).timestamp())))
        self.assertEqual(self.db.get(bid).state,'cancelled')
        self.bot.on_edit(dict(order,text='263 8pm 350',edit_date=int(at(14,5).timestamp())))
        self.assertEqual(self.db.get(bid).state,'cancelled')

    def test_edited_sp_original_changes_only_that_booking(self):
        desk = fixture.fixture.DESK
        self.db.add_source(desk)
        self.db.set_default(60)
        data = self.post(None,39,'263 8pm 255',at(12))
        before = self.db.lookup(desk,39)
        self.bot.on_edit(dict(data,text='263 9pm 355 2h',edit_date=int(at(14).timestamp())))
        after = self.db.lookup(desk,39)
        self.assertEqual((after.id,after.start,after.end,after.amount),(before.id,at(21),at(23),'355'))

    def test_chinese_compact_time_change_only_updates_quoted_booking(self):
        original = self.post('263',10,'145pm 263 250',at(12,47))
        room = fixture.ROOMS['263']
        bid = self.db.lookup(room,10).id
        self.post('263',11,'换230pm 299 250',at(12,50),reply_to_message=original)
        self.assertEqual(self.db.get(bid).start,at(13,45))
        for _ in range(2):
            self.post('263',12,'换230pm 263 250',at(12,51),reply_to_message=original)
        item, = self.db.upcoming('263',at(13))
        self.assertEqual((item.id,item.start,item.end,item.amount),(bid,at(14,30),at(15,30),'250'))

    def test_reply_to_applied_time_change_cancels_only_its_original(self):
        first = self.post('263',10,'145pm 263 250',at(12,47))
        other = self.post('263',11,'263 5pm 250',at(12,48))
        change = self.post('263',12,'换230pm 263 250',at(12,51),reply_to_message=first)
        room = fixture.ROOMS['263']
        bid = self.db.lookup(room,10).id
        for _ in range(2):
            self.post('263',13,'Cc',at(13,51),reply_to_message=change)
        self.assertEqual(self.db.get(bid).state,'cancelled')
        self.assertEqual(self.db.lookup(room,other['message_id']).state,'sent')
        self.assertEqual(self.db._db.execute(
            'SELECT quoted FROM cc_trials WHERE chat=? AND mid=13',(room,)).fetchone()[0],bid)

    def test_reply_to_conflicting_retime_does_not_cancel_either_booking(self):
        first = self.post('263',10,'263 2pm 250',at(12))
        self.post('263',11,'263 4pm 250',at(12,1))
        change = self.post('263',12,'Change 4pm',at(12,2),reply_to_message=first)
        self.post('263',13,'取消',at(12,3),reply_to_message=change)
        self.assertEqual(len(self.db.upcoming('263',at(13))),2)

    def test_confirmed_price_attaches_native_in_and_out_and_prevents_no_show(self):
        original = self.post('263',10,'1pm 263 250',at(12,47))
        room = fixture.ROOMS['263']
        bid = self.db.lookup(room,10).id
        self.post('263',11,'R',at(12,59),reply_to_message=original)
        self.post('263',12,'240',at(13,4))
        self.assertEqual(self.db.get(bid).amount,'250')
        for _ in range(2):
            self.post('263',13,'1in240',at(13,4,51),sender=fixture.WORKER)
        self.db.release_no_shows(at(13,20))
        for _ in range(2):
            self.post('263',14,'1Out240',at(13,30,45),sender=fixture.WORKER)
        item = self.db.get(bid)
        self.assertEqual((item.start,item.end,item.amount,item.state),(at(13,4),at(13,30),'240','sent'))
        visit, = self.db._db.execute('SELECT mid,checkout_mid FROM ordinary_visits WHERE booking_id=?',(bid,))
        self.assertEqual(tuple(visit),(13,14))

    def test_different_authors_bare_price_cannot_reprice_a_visit(self):
        original = self.post('263',10,'1pm 263 250',at(12,47))
        self.post('263',11,'R',at(12,59),reply_to_message=original)
        self.post('263',12,'240',at(13,4),sender={'id':945})
        self.post('263',13,'1in240',at(13,5),sender=fixture.WORKER)
        self.assertEqual(self.db.lookup(fixture.ROOMS['263'],10).amount,'250')
        self.assertFalse(self.db._db.execute('SELECT 1 FROM ordinary_visits').fetchone())

    def test_session_count_is_independent_of_duration(self):
        for form, minutes in [('263 4.45pm 3s 315', None), ('263 4:45pm\n2h3s RM315', 120)]:
            parsed = booking.parse_order(booking._ordinary_work_line(form), at(16))
            self.assertEqual((parsed.minutes, parsed.amount, parsed.start), (minutes, '315', at(16,45)))
        self.assertIsNone(booking._retime_clock({'text':'Change 5pm later?', 'date':int(at(16).timestamp())}))

    def test_native_checkin_can_recover_a_missed_original_and_checkout_early(self):
        when = at(16)
        original = {'chat': {'id': fixture.ROOMS['263'], 'type':'supergroup'}, 'message_id': 30,
                    'date': int(when.timestamp()), 'text': '263 4.45pm\n2h3s 415', 'from':fixture.SOURCE}
        for _ in range(2):
            self.post('263', 31, 'In3/415', at(16,41), sender=fixture.WORKER, reply_to_message=original)
        b, = self.db.upcoming('263', at(16))
        self.assertEqual((b.start,b.end,b.amount), (at(16,41),at(18,41),'415'))
        self.assertEqual(self.db.lookup(fixture.ROOMS['263'],30).id,b.id)
        self.post('263', 32, 'Out 3', at(17,7), sender=fixture.WORKER)
        self.assertEqual(self.db.get(b.id).end,at(17,7))
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))

    def test_unmatched_signal_updates_status_without_any_review_message(self):
        self.wire.reset_mock()
        self.host.dispatch('In3/415', chat=fixture.ROOMS['263'], mid=78, **{'from':fixture.WORKER})
        self.wire.assert_not_called()
        self.assertFalse(self.db.open_order_reviews(fixture.fixture.DAY))
        case, = self.db._db.execute("SELECT closed,automatic_outcome,hold_ends FROM work_order_reviews")
        self.assertEqual((case['closed'],case['automatic_outcome']), (1,'checkin_hold'))
        self.assertIsNotNone(case['hold_ends'])

    def test_arrival_reply_links_early_visit_and_its_changed_price_checkout(self):
        order = self.post('263', 10, '263 6.30pm 315', at(14))
        self.post('263', 11, 'R Nami', at(17,47), reply_to_message=order,
                  entities=[{'type':'text_mention','offset':2,'length':4,'user':fixture.WORKER}])
        self.post('263', 12, 'W:1/315', at(17,59), sender=fixture.WORKER)
        self.post('263', 13, 'F:1/325', at(18,17), sender=fixture.WORKER)
        row, = self.db.upcoming('263', at(17))
        self.assertEqual((row.start,row.end,row.amount), (at(17,59),at(18,17),'315'))
        self.post('263', 14, 'W:2/360', at(18,25), sender=fixture.WORKER)
        self.post('263', 15, 'F:2/330', at(18,44))
        self.assertNotIn('263', self.db.available_codes(at(18,45),60))
        self.post('263', 16, 'F:2/330', at(18,46), sender=fixture.WORKER)
        self.assertIn('263', self.db.available_codes(at(18,46),60))
        self.assertEqual(booking._historical_work_signal('Out 3/2/320'), ('out3/320',None))

    def test_early_checkin_quoting_native_caption_keeps_original_price(self):
        original = dict(chat={'id':fixture.ROOMS['263'],'type':'supergroup'},message_id=20,
                        date=int(at(18).timestamp()),photo=[{}],caption='7pm 1h2s 320\nPG',
                        **{'from':fixture.SOURCE})
        self.post('263', 21, 'W:2/360', at(18,25), sender=fixture.WORKER, reply_to_message=original)
        self.post('263', 22, 'F:2/330', at(18,44), sender=fixture.WORKER)
        b, = self.db.upcoming('263', at(18))
        self.assertEqual((b.start,b.end,b.amount), (at(18,25),at(18,44),'320'))
