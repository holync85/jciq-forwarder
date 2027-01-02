import csv
import io
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sp_booking_plugin as booking
from test_source_topics import ContinueHandling, Host


CLOCK = datetime(2028, 2, 11, 0, 15, tzinfo=booking.MYT)
DAY = booking.duty_day(CLOCK)
OWNER = 81
VIEWER = 79
DESK = -13
ROOM = -14


class TestOvernightBook(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {'BOOKING_DB': str(Path(tmp.name) / 'test.db'),
                                'OVNBOOK_USER_ID': str(VIEWER)}).start()
        patch.dict(sys.modules, {'telebot.handler_backends':
                                 SimpleNamespace(ContinueHandling=ContinueHandling)}).start()
        self.wire = patch.object(booking.Telegram, '_call', return_value={'message_id': 123}).start()
        patch.object(booking, 'datetime', wraps=datetime).start().now.return_value = CLOCK
        patch('test_source_topics.datetime', wraps=datetime).start().now.return_value = CLOCK
        self.host = Host()
        self.db = booking.install(self.host, OWNER)
        self.addCleanup(self.db.close)
        self.db.add_source(DESK)
        for code in ['A1','A2','B1','C1']:
            self.db.set_route(code, ROOM)

    def private(self, uid, text='/Ovnbook@TestBot', **fields):
        self.private_mid = getattr(self, 'private_mid', 0) + 1
        fields.setdefault('mid', self.private_mid)
        return self.host.dispatch(text, chat=uid, chat_type='private', forum=False,
                                  **{'from': {'id': uid}, **fields})

    def grouped_order(self):
        start = CLOCK.replace(hour=23, minute=0) - timedelta(days=1)
        header = ('sample-pair', DAY.isoformat(), 'North, "Night" 🧸', 'internal note',
                  '=Two\tworkers\npackage, "choice"', 100, 20, 120)
        self.db._db.execute('INSERT INTO ovn_orders VALUES (?,?,?,?,?,?,?,?)', header)
        result = []
        for mid, (code, amount) in enumerate([('A2','120'), ('A1','0')], 1):
            reserved = self.db.reserve(DESK, mid, code, start, 480, amount, overnight=True, origin='Desk group')
            bid = reserved.booking.id
            self.db.claim(bid)
            self.db.mark_sent(bid, 90+bid)
            self.confirm_checkin(bid)
            self.db._db.execute('INSERT INTO ovn_order_members VALUES (?,?)', (bid, header[0]))
            result.append(bid)
        return result

    def confirm_checkin(self, bid):
        row = self.db.get(bid)
        self.db._db.execute("INSERT INTO booking_attendance VALUES(?,?,?,?)",
                            (bid, ROOM, 200+bid, int(row.start.timestamp())))

    def test_dated_inquiry_on_new_year_with_and_without_booking(self):
        now = datetime(2026, 12, 31, 15, 2, tzinfo=booking.MYT)
        booking.datetime.now.return_value = now
        self.db.set_route('251', ROOM)
        self.assertTrue(self.host.dispatch('251 4/1 ovn ada sis?', chat=DESK, mid=89))
        answer = self.wire.call_args.args[1]['text']
        self.assertIn('04/01/2027', answer)
        self.assertIn('暂无已登记', answer)
        self.assertIn('Working List 尚未录入', answer)
        self.assertIsNone(self.db.lookup(DESK, 89))
        start = datetime(2027, 1, 5, 1, tzinfo=booking.MYT)
        bid = self.db.reserve(DESK, 90, '251', start, 480, '990', overnight=True,
                              record_only=True, origin='private-source').booking.id
        self.assertTrue(self.host.dispatch('251 检查 4/1 有没有ovn', chat=-101, topic=3))
        answer = self.wire.call_args.args[1]['text']
        self.assertIn('已订过夜 · 次日 1am–次日 9am', answer)
        self.assertNotIn('private-source', answer)
        self.assertNotIn('990', answer)
        self.assertTrue(self.db.cancel(bid))
        self.assertTrue(self.private(OWNER, '/ovn 251 4/1'))
        self.assertIn('暂无已登记', self.wire.call_args.args[1]['text'])

    def test_dated_inquiry_uses_requested_days_overnight_roster(self):
        start = datetime(2028, 2, 13, 11, tzinfo=booking.MYT)
        self.db.import_duty(start.date(), ['A1'], 100, 1, 100,
                            windows={'A1': (start, start + timedelta(hours=16))},
                            overnight={'A1': ('🇹🇭', True)})
        self.private(OWNER, '/ovn A1 13/2')
        self.assertIn('可接 8 小时 OVN，最早 11am', self.wire.call_args.args[1]['text'])
        self.private(OWNER, '/ovn A2 13/2')
        self.assertIn('当天未排班', self.wire.call_args.args[1]['text'])
        self.private(OWNER, '/ovn A2 31/2')
        self.assertIn('请核对日期', self.wire.call_args.args[1]['text'])

    def test_bound_prebooking_group_queries_forwarded_records_and_tracks_edits(self):
        now = datetime(2026, 12, 31, 15, tzinfo=booking.MYT)
        booking.datetime.now.return_value = now
        host_date = sys.modules['test_source_topics'].datetime.now
        host_date.return_value = now
        self.db.set_route('908', ROOM)
        text = '908 3/1 11pm 8h ic ovn 750'
        self.host.dispatch(text, chat=-501, mid=40)
        self.private(OWNER, '/ovn 908 3/1')
        self.assertNotIn('预订群有', self.wire.call_args.args[1]['text'])
        self.assertTrue(self.host.dispatch('/ovnfeed', chat=-501, owner=True))
        self.host.dispatch(text, chat=-501, mid=40, forward_origin={'type':'user'})
        self.private(OWNER, '/ovn 908 3/1')
        self.assertIn('预订群有 OVN 记录 · 11pm · 8 小时', self.wire.call_args.args[1]['text'])
        self.assertIsNone(self.db.lookup(-501, 40))
        self.host.dispatch(text.replace('3/1','4/1'), chat=-501, mid=40, edited=True,
                           edit_date=int(now.timestamp())+10)
        self.private(OWNER, '/ovn 908 3/1')
        self.assertNotIn('预订群有', self.wire.call_args.args[1]['text'])
        self.private(OWNER, '/ovn 908 4/1')
        self.assertIn('预订群有', self.wire.call_args.args[1]['text'])
        host_date.return_value = now + timedelta(seconds=20)
        self.host.dispatch('cc', chat=-501, mid=51,
                           reply_to_message={'chat': {'id': -501}, 'message_id':40})
        self.private(OWNER, '/ovn 908 4/1')
        self.assertNotIn('预订群有', self.wire.call_args.args[1]['text'])

    def test_reference_group_package_lines_pins_and_questions(self):
        now = datetime(2026, 12, 31, 15, tzinfo=booking.MYT)
        rows = booking._dated_reference_rows('2/1 拜6\n275 12hr 1100\n283 12hr 1100', now)
        self.assertEqual(sorted((c, d.isoformat(), t, m) for c,d,t,m in rows),
                         [(c,'2027-01-02',None,720) for c in ('275','283')])
        for line in ['251 4/1 ovn ada sis?', '268 12h date 11-13 wait confirm',
                     '3/1 11pm reach 8hour 3shot 980-810', '31/12/2027 (Thursday)\n280 11pm 800 8hrs3s']:
            self.assertEqual(booking._dated_reference_rows(line, now), [])
        self.db.set_route('280', ROOM)
        self.db.bind_overnight_reference_group(-501)
        row = dict(chat={'id':-501}, date=int(now.timestamp()), message_id=11,
                   text='01/01/2027 (Friday)\n280 11pm 800 8hrs3s')
        self.db.observe_overnight_reference(dict(chat=row['chat'], pinned_message=row))
        self.db.observe_overnight_reference(row)
        self.assertEqual(len(self.db.overnight_reference_slots('280', now.date()+timedelta(days=1))),1)

    def test_midnight_time_before_code_blocks_only_the_named_business_day(self):
        posted = datetime(2027, 1, 1, 22, 24, tzinfo=booking.MYT)
        day = date(2027, 1, 2)
        start = datetime(2027, 1, 3, 0, tzinfo=booking.MYT)
        self.db.set_route('251', ROOM)
        self.db.bind_overnight_reference_group(-501)
        original = dict(chat={'id': -501}, date=int(posted.timestamp()), message_id=20,
                        text='明天 2/1\n12am 251 1020+80 12h 4s')
        self.db.observe_overnight_reference(dict(chat=original['chat'], pinned_message=original))
        self.db.observe_overnight_reference(original)
        self.assertEqual([tuple(r) for r in self.db.overnight_reference_slots('251', day)],
                         [(int(start.timestamp()), 720)])
        self.assertFalse(self.db.overnight_reference_slots('251', start.date()))
        for text in ('2/1 12am 251 1020+80 12h 4s?', '2/1 12am 251 1020+80 12h 4s wait',
                     '2/1 12am 251 1020+80', '2/1 12am 251 1020+80 12h 4s cc'):
            self.assertFalse(booking._dated_reference_rows(text, posted))
        self.db.observe_overnight_reference(dict(original, message_id=21, text='cc', reply_to_message=original))
        self.assertFalse(self.db.overnight_reference_slots('251', day))

    def test_confirmed_overnights_fill_original_slots_independently(self):
        stamp = datetime(2027, 1, 2, 11, tzinfo=booking.MYT)
        booking.datetime.now.return_value = stamp
        for code in ('251', '900'):
            self.db.set_route(code, ROOM)
        self.db.bind_overnight_reference_group(-501)
        def post(mid, text, **fields):
            msg = dict(chat={'id': -501}, date=int(stamp.timestamp()) + mid,
                       message_id=mid, text=text, **fields)
            self.db.observe_overnight_reference(msg)
            return msg
        def report():
            self.private(OWNER, '/ovndates 4/1')
            free, booked = self.wire.call_args.args[1]['text'].split('OVN Booking')
            self.assertNotIn('251', free)
            self.assertNotIn('900', free)
            return booked.strip().splitlines()
        group = post(10, '4/1 的 251 和 900 都确认包夜，时间待补')
        self.assertEqual(report(), ['251👉时间待补', '900👉时间待补'])
        post(11, '10pm', reply_to_message=group)
        self.assertEqual(report(), ['251👉时间待补', '900👉时间待补'])
        update = post(12, '251 11pm 8h', reply_to_message=group)
        self.assertEqual(report(), ['251👉11pm', '900👉时间待补'])
        post(13, '4/1 900 9pm')
        post(14, '改到 凌晨12点', reply_to_message=update)
        post(15, '900 4/1 9pm OVN')
        self.db.observe_overnight_reference(update)
        self.db.observe_overnight_reference(dict(chat=group['chat'], pinned_message=group))
        rows = self.db._db.execute('SELECT mid,code,starts,minutes FROM ovn_reference_slots ORDER BY code').fetchall()
        self.assertEqual([tuple(r) for r in rows], [
            (10, '251', int(datetime(2027, 1, 5, 0, tzinfo=booking.MYT).timestamp()), 480),
            (10, '900', int(datetime(2027, 1, 4, 21, tzinfo=booking.MYT).timestamp()), None)])
        self.assertEqual(len(report()), 2)

    def test_confirm_reply_to_inquiry_then_fill_time(self):
        stamp = datetime(2027, 1, 2, 12, tzinfo=booking.MYT)
        self.db.set_route('251', ROOM)
        self.db.set_route('900', ROOM)
        self.db.bind_overnight_reference_group(-501)
        def post(mid, text, reply=None):
            message = dict(chat={'id': -501}, message_id=mid, date=int(stamp.timestamp())+mid,
                           text=text, reply_to_message=reply)
            self.db.observe_overnight_reference(message)
            return message
        inquiry = post(1, '251 4/1 ovn ada sis?')
        post(2, '11pm', inquiry)
        post(3, '+多一个900', inquiry)
        post(4, '251 4/1 OVN not confirmed')
        self.assertFalse(self.db._db.execute('SELECT 1 FROM ovn_reference_slots').fetchone())
        confirm = post(5, 'confirmed', inquiry)
        post(6, '+多一个900', confirm)
        post(7, '11pm', inquiry)
        post(8, '改到 10pm', confirm)
        rows = self.db._db.execute('SELECT mid,code,starts FROM ovn_reference_slots ORDER BY code').fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1, '251', int(stamp.replace(day=4,hour=22).timestamp())),
                                                    (6, '900', None)])

    def test_standalone_time_requires_a_unique_pending_overnight(self):
        date_sent = int(datetime(2027, 1, 2, 12, tzinfo=booking.MYT).timestamp())
        self.db.bind_overnight_reference_group(-501)
        self.db.set_route('251', ROOM)
        def post(mid, text, **fields):
            self.db.observe_overnight_reference(dict(chat={'id': -501}, date=date_sent+mid,
                message_id=mid, text=text, **fields))
        post(11, '4/1 confirmed ovn 251 time pending')
        post(12, '251 9pm')
        post(13, '251 5/1 确认包夜 时间还没定')
        post(14, '251 11pm')
        rows = self.db._db.execute('SELECT mid,starts FROM ovn_reference_slots ORDER BY mid').fetchall()
        self.assertEqual([tuple(r) for r in rows], [(11, int(datetime(2027,1,4,21,tzinfo=booking.MYT).timestamp())),
                                                   (13, None)])
        post(13, '251 5/1 确认包夜 晚上11点半', edit_date=date_sent+15)
        self.assertEqual([tuple(r) for r in self.db.overnight_reference_slots('251', date(2027,1,5))],
                         [(int(datetime(2027,1,5,23,30,tzinfo=booking.MYT).timestamp()), None)])

    def test_dated_sections_without_roster_and_duplicate_source(self):
        stamp = datetime(2027, 1, 2, 11, tzinfo=booking.MYT)
        booking.datetime.now.return_value = stamp
        self.db.set_route('251', ROOM)
        self.db.bind_overnight_reference_group(-501)
        message = dict(chat={'id':-501}, date=int(stamp.timestamp()), message_id=100,
                       text='2/1 251 OVN')
        self.db.observe_overnight_reference(message)
        self.db.observe_overnight_reference(dict(message, message_id=101, text='2/1 251 11pm OVN 8h'))
        self.private(OWNER, '/ovndates 2/1')
        available, booked = self.wire.call_args.args[1]['text'].split('OVN Booking')
        self.assertIn('名单待确认', available)
        self.assertNotIn('251', available)
        self.assertEqual(booked.strip(), '251👉11pm')

    def test_worker_overnight_calendar_across_new_year_departure_and_return(self):
        now = datetime(2027, 1, 1, 1, tzinfo=booking.MYT)
        booking.datetime.now.return_value = now
        self.db.set_route('251', ROOM)
        self.db.bind_overnight_reference_group(-501)
        original = dict(chat={'id':-501}, date=int(now.timestamp()))
        def record(mid, text):
            self.db.observe_overnight_reference(dict(original, message_id=mid, text=text))
        def calendar():
            self.assertTrue(self.private(OWNER, '/Ovndates 251'))
            return self.wire.call_args.args[1]['text'].splitlines()
        start = datetime(2027, 1, 3, 1, tzinfo=booking.MYT)
        bid = self.db.reserve(DESK, 90, '251', start, 480, '990', overnight=True, record_only=True).booking.id
        record(1, '251 4/1 11pm 8h ic ovn 750')
        self.assertEqual(len(calendar()), 16)
        self.assertEqual(calendar()[-1], '14/1 free')
        record(2, '251 5/1 Out')
        self.assertEqual(calendar(), ['251', '31/12 free', '1/1 free', '2/1 book', '3/1 free', '4/1 book'])
        self.db.cancel(bid)
        self.assertIn('2/1 free', calendar())
        record(3, '251 12/1 Return')
        self.assertEqual(calendar()[-3:], ['12/1 free', '13/1 free', '14/1 free'])
        self.assertNotIn('5/1 free', calendar())

    def test_ovndates_omits_departed_codes_and_skips_new_overnights_for_them(self):
        now = datetime(2026, 12, 31, 15, tzinfo=booking.MYT)
        booking.datetime.now.return_value = now
        day = now.date()
        start = now.replace(hour=11)
        codes = ['251', '222', '908', 'MM', '265']
        for code in codes:
            self.db.set_route(code, ROOM)
        self.db.import_duty(day, codes, 100, 1, 100,
                            windows=dict.fromkeys(codes, (start,start+timedelta(hours=16))),
                            overnight={**dict.fromkeys(codes, ('🇹🇭', True)), 'MM': ('🇲🇾', True), '251': ('🇲🇾🇹🇭', True)})
        self.db.bind_overnight_reference_group(-501)
        original = {'chat':{'id':-501}, 'date':int(now.timestamp()), 'message_id':11}
        self.db.observe_overnight_reference(dict(original,text='251 X.Niu 03/01 Out\n222 Koy 05/01 Out'))
        self.db.observe_overnight_reference(dict(original,message_id=12,text='251 4/1 11pm 8h ic ovn 750'))
        self.db.observe_overnight_reference(dict(original,message_id=13,text='Out 1'))
        self.assertTrue(self.private(OWNER, '/Ovndates 4/1'))
        result = self.wire.call_args.args[1]['text']
        self.assertEqual(result.splitlines(), ['04/01/2027 · OVN Available（预计）', '🇲🇾 MM', '🇹🇭 265/908', '', 'OVN Booking', '暂无'])
        self.assertFalse(self.db.overnight_reference_slots('251', day+timedelta(days=4)))
        self.private(OWNER, '/ovn 251 4/1')
        self.assertEqual(self.wire.call_args.args[1]['text'].splitlines()[1:], ['已 OUT。'])
        self.db.observe_overnight_reference(dict(original,message_id=14,text='251 4/1 Return'))
        self.private(OWNER, '/Ovndates 4/1')
        result = self.wire.call_args.args[1]['text']
        self.assertNotIn('冲突', result)
        self.assertIn('🇲🇾🇹🇭 251', result)
        self.db.observe_overnight_reference(dict(original,message_id=15,text='251 4/1 11pm 8h ic ovn 750'))
        self.private(OWNER, '/Ovndates 4/1')
        available, booked = self.wire.call_args.args[1]['text'].split('OVN Booking')
        self.assertNotIn('251', available)
        self.assertIn('🇲🇾🇹🇭 251👉11pm', booked)
        self.db.observe_overnight_reference(dict(original,message_id=16,text='251 4/1 OUT'))
        self.private(OWNER, '/Ovndates 4/1')
        available, booked = self.wire.call_args.args[1]['text'].split('OVN Booking')
        self.assertNotIn('251', available)
        self.assertIn('🇲🇾🇹🇭 251👉11pm', booked)
        self.assertTrue(self.host.dispatch('/OVNDATES@testbot 31/2', chat=-501))
        self.assertIn('请发 /Ovndates', self.wire.call_args.args[1]['text'])

    def test_pair_is_one_order_and_amount_once_even_with_an_explicit_tag(self):
        first, second = self.grouped_order()
        self.assertTrue(self.private(VIEWER))
        method, payload = self.wire.call_args.args
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(payload['chat_id'], VIEWER)
        text = payload['text']
        source = 'North, "Night" 🧸'
        service = '=Two workers package, "choice"'
        self.assertEqual(booking._BOARD_FOOTER.sub('', text).split('\n\n'), [
            '10/02 · OVN 已订',
            f'A2 + A1 · {source}\n11pm-7am\n{service}\nRM100 + RM20 = RM120',
            '1 单 · 2 个编号 · RM120',
        ])
        self.assertNotIn('internal note', text)
        self.assertNotIn('entities', payload)
        self.assertNotIn('parse_mode', payload)
        buttons = [b for row in payload['reply_markup']['inline_keyboard'] for b in row]
        self.assertEqual([b['text'] for b in buttons], ['复制表格'])
        copy = buttons[0]['copy_text']['text']
        self.assertIn('10/02/2028', copy)
        self.assertNotIn('\t', copy + text)
        copy_rows = list(csv.reader(io.StringIO(copy), strict=True))
        self.assertTrue(all(len(row) == 5 for row in copy_rows))
        self.assertEqual(copy_rows[1], ['11pm-7am', source, 'A2+A1', "'" + service, '100+20=120'])
        self.assertEqual(copy_rows[2], ['合计', '1 单', '2 个编号', '', '120'])
        self.assertLessEqual(len(copy.encode('utf-16-le')) // 2, 256)
        self.assertTrue(self.db.cancel(second))
        self.private(OWNER)
        text = self.wire.call_args.args[1]['text']
        self.assertIn('部分取消', text)
        self.assertIn('1 单 · 1 个编号 · RM120', text)
        self.assertNotIn('A1', text)
        self.assertTrue(self.db.cancel(first))
        self.private(VIEWER)
        self.assertIn('暂无已登记过夜订单', self.wire.call_args.args[1]['text'])

    def test_latest_book_refreshes_in_place_with_updated_copy_after_restart(self):
        first, second = self.grouped_order()
        self.wire.side_effect = [{'message_id': 401}, {'message_id': 402}]
        self.private(VIEWER)
        self.private(VIEWER)
        self.wire.side_effect = None
        self.wire.reset_mock()
        self.assertTrue(self.db.cancel(second))
        boards = booking._LiveAvailabilityBoards(self.db, booking.Telegram("test"), OWNER, "testbot", VIEWER)
        boards.refresh(CLOCK)
        method, payload = self.wire.call_args.args
        self.wire.assert_called_once()
        self.assertEqual((method, payload['chat_id'], payload['message_id']), ('editMessageText', VIEWER, 402))
        self.assertIn('1 单 · 1 个编号 · RM120', payload['text'])
        self.assertIn('最后更新', payload['text'])
        copied = payload['reply_markup']['inline_keyboard'][0][0]['copy_text']['text']
        self.assertIn('A2', copied)
        self.assertNotIn('A1', copied)
        self.wire.reset_mock()
        boards.refresh(CLOCK)
        self.wire.assert_not_called()
        self.assertTrue(self.db.cancel(first))
        boards.refresh(CLOCK)
        self.assertIn('暂无已登记过夜订单', self.wire.call_args.args[1]['text'])

    def test_group_with_different_actual_end_times_shows_each_member_once(self):
        first, second = self.grouped_order()
        self.db._db.execute('UPDATE bookings SET ends=ends-3600 WHERE id=?', (second,))
        self.private(VIEWER)
        payload = self.wire.call_args.args[1]
        for text in (payload['text'], payload['reply_markup']['inline_keyboard'][0][0]['copy_text']['text']):
            self.assertIn('A2 11pm-7am / A1 11pm-6am', text)
        self.assertIn('1 单 · 2 个编号 · RM120', payload['text'])

    def test_book_and_copy_show_each_members_flag_from_the_order_duty_day(self):
        for offset, flags in [
            (0, {'A2': '🇹🇭', 'A1': '🇲🇾🇹🇭', 'B1': '🇲🇾'}),
            (1, dict.fromkeys(['A2', 'A1', 'B1', 'C1'], '🇮🇩')),
        ]:
            day = DAY + timedelta(days=offset)
            opens = datetime.combine(day, datetime.min.time(), tzinfo=booking.MYT) + timedelta(hours=11)
            self.db.import_duty(day, list(flags), 100 + offset, 1, 100 + offset,
                                windows=dict.fromkeys(flags, (opens, opens + timedelta(hours=16))),
                                overnight={code: (flag, True) for code, flag in flags.items()})

        self.grouped_order()
        self.db.reserve(DESK, 31, 'B1', CLOCK, 480, '10', overnight=True, origin='Desk')
        self.db.reserve(DESK, 32, 'C1', CLOCK + timedelta(minutes=1), 480, '20',
                        overnight=True, origin='Desk')
        self.assertEqual([row.codes for row in self.db.overnight_orders(DAY)],
                         [('A2', 'A1'), ('B1',), ('C1',)])
        self.assertTrue(self.private(VIEWER))
        payload = self.wire.call_args.args[1]
        self.assertIn('🇹🇭 A2 + 🇲🇾🇹🇭 A1 · ', payload['text'])
        self.assertIn('🇲🇾 B1 · ', payload['text'])
        self.assertIn('\n\nC1 · ', payload['text'])
        self.assertNotIn('🇮🇩', payload['text'])
        self.assertIn('3 单 · 4 个编号 · RM150', payload['text'])
        copy = ''.join(button['copy_text']['text'] for row in payload['reply_markup']['inline_keyboard']
                       for button in row)
        rows = list(csv.reader(io.StringIO(copy), strict=True))
        self.assertEqual([row[2] for row in rows[1:] if row[0] != '合计'],
                         ['🇹🇭 A2+🇲🇾🇹🇭 A1', '🇲🇾 B1', 'C1'])

    def test_book_and_copy_repeat_a_shared_flag_for_both_members(self):
        self.grouped_order()
        codes = ['A2', 'A1']
        self.db.import_duty(DAY, codes, 100, 1, 100,
                            windows=dict.fromkeys(codes, (CLOCK - timedelta(hours=8), CLOCK + timedelta(hours=3))),
                            overnight=dict.fromkeys(codes, ('🇹🇭', True)))
        self.assertTrue(self.private(VIEWER))
        payload = self.wire.call_args.args[1]
        self.assertIn('🇹🇭 A2 + 🇹🇭 A1 · ', payload['text'])
        copy = ''.join(button['copy_text']['text'] for row in payload['reply_markup']['inline_keyboard']
                       for button in row)
        rows = list(csv.reader(io.StringIO(copy), strict=True))
        self.assertEqual(rows[1][2], '🇹🇭 A2+🇹🇭 A1')
        self.assertEqual(rows[-1], ['合计', '1 单', '2 个编号', '', '120'])

    def test_both_canonical_and_record_track_only_explicit_overnight_orders(self):
        sent = int(CLOCK.timestamp())
        def send_order(mid, text, who=77):
            data = {'chat':{'id':DESK, 'type':'supergroup', 'title':'Night 🐼 desk'},
                    'from':{'id':who}, 'date':sent, 'message_id':mid,'text':text}
            for predicate, handler in self.host.handlers:
                obj = SimpleNamespace(json=data)
                if predicate(obj) and not isinstance(handler(obj), ContinueHandling):
                    break
        send_order(19, 'A1 1am 125.50 8h OVN')
        send_order(19, 'A1 1am 125.50 8h OVN')
        send_order(21, '/record B1 2028-02-10 11pm 190 OVN 8jam', OWNER)
        send_order(22, 'C1 1am 888 8h')  # a long ordinary booking
        result = self.db.overnight_orders(DAY)
        self.assertEqual([r.codes for r in result], [('B1',), ('A1',)])
        self.assertEqual([r.total for r in result], [Decimal('190'), Decimal('125.50')])
        self.assertEqual([r.origin for r in result], ['Night 🐼 desk', 'Night 🐼 desk'])
        self.confirm_checkin(self.db.lookup(DESK,21).id)
        self.assertTrue(self.private(VIEWER))
        text = self.wire.call_args.args[1]['text']
        self.assertIn('Night 🐼 desk', text)
        self.assertIn('1am-9am\nOVN 8H\nRM125.50', text)
        self.assertNotIn('C1', text)
        self.assertIn('2 单 · 2 个编号 · RM315.50', text)
        self.assertEqual(self.db.overnight_orders(DAY + timedelta(days=1)), [])

    def test_midnight_noon_and_minutes_match_in_message_and_copied_table(self):
        evening = CLOCK.replace(hour=21, minute=10) - timedelta(days=1)
        midnight = CLOCK.replace(hour=0, minute=0)
        for mid, code, start, minutes in [(30, 'A1', evening, 170), (31, 'B1', midnight, 720)]:
            self.confirm_checkin(self.db.reserve(DESK, mid, code, start, minutes, '10', overnight=True).booking.id)
        self.assertTrue(self.private(VIEWER))
        report = self.wire.call_args.args[1]
        intervals = ['9.10pm-12am', '12am-12pm']
        for interval in intervals:
            self.assertIn(interval, report['text'].splitlines())
        copy = ''.join(button['copy_text']['text'] for row in report['reply_markup']['inline_keyboard']
                       for button in row)
        self.assertEqual([row[0] for row in list(csv.reader(io.StringIO(copy)))[1:-1]], intervals)

    def test_private_identity_requirement_does_not_expand_admin_access(self):
        for user in [OWNER, VIEWER]:
            self.assertTrue(self.private(user))
        self.wire.reset_mock()
        self.assertFalse(self.private(15))
        self.assertFalse(self.private(VIEWER, **{'from': {'id': OWNER}}))
        self.assertFalse(self.private(VIEWER, sender_chat={'id': DESK}))
        self.assertFalse(self.private(VIEWER, **{'from': {'id': VIEWER, 'is_bot': True}}))
        self.assertFalse(self.private(VIEWER, '/ovnbook@OtherBot'))
        self.assertFalse(self.private(VIEWER, edited=True))
        self.assertFalse(self.private(VIEWER, '/release 1'))
        self.assertFalse(self.host.dispatch('/ovnbook', chat=DESK, owner=True))
        self.assertFalse(self.host.dispatch('/ovnbook', chat=DESK, topic=3, **{'from':{'id': VIEWER}}))
        self.wire.assert_not_called()

    def test_private_overnight_availability_requires_exact_authorized_viewer(self):
        with patch.object(self.db, 'overnight_starts', return_value=[('T1', '🇹🇭', int(CLOCK.timestamp()))]):
            for user in (VIEWER, OWNER):
                self.assertTrue(self.private(user, '/OvN@TestBot'))
                self.assertEqual(self.wire.call_args.args[1]['text'], booking._stamp_board('Ovn list\n🇹🇭 T1', CLOCK))
                self.assertEqual(self.wire.call_args.args[1]['chat_id'], user)
            self.assertTrue(self.host.dispatch('/OvN', chat=-99, topic=8))
            self.assertEqual(self.wire.call_args.args[1]['message_thread_id'], 8)
        self.wire.reset_mock()
        for cmd in ('/agenda T1', '/release 1', '/ovn@OtherBot'):
            self.assertFalse(self.private(VIEWER, cmd))
        self.assertFalse(self.private(17, '/OVN'))
        self.assertFalse(self.private(VIEWER, '/OVN', **{'from': {'id': OWNER}}))
        self.assertFalse(self.private(VIEWER, '/OVN', sender_chat={'id': DESK}))
        self.assertFalse(self.private(VIEWER, '/OVN', **{'from': {'id': VIEWER, 'is_bot': True}}))
        self.assertFalse(self.private(VIEWER, '/OVN', edited=True))
        self.wire.assert_not_called()

    def test_now_private_and_group_use_same_duty_rows_and_flags(self):
        codes = ['A2', 'A10', 'B1', 'C1', 'D1']
        for code in codes:
            self.db.set_route(code, ROOM)
        window = (CLOCK - timedelta(hours=1), CLOCK + timedelta(hours=3))
        flags = {'A2': ('🇹🇭', False), 'A10': ('🇹🇭', True), 'B1': ('🇲🇾', True),
                 'C1': ('🇲🇾🇹🇭', True), 'D1': ('🇮🇩', True)}
        self.db.import_duty(DAY, codes, int(CLOCK.timestamp()), 1, int(CLOCK.timestamp()),
                            windows=dict.fromkeys(codes, window), overnight=flags)
        # A later compact update can add staff with no recorded nationality.
        self.db.set_route('X', ROOM)
        self.db.set_duty(DAY, codes + ['X'])
        # Bookings touching the one-hour boundary only affect the longer query.
        self.db.reserve(DESK, 99, 'D1', CLOCK + timedelta(hours=1), 60, '10')
        text = ('Now\n🇲🇾 B1\n🇲🇾🇹🇭 C1'
                '\n🇹🇭 A2/A10\n🇮🇩 D1\n国旗未注明 X\n\n最后更新：11/02/2028 12:15:00am（马来西亚时间）')
        for user in [OWNER, VIEWER]:
            self.assertTrue(self.private(user, '/NoW@TestBot'))
            self.assertEqual(self.wire.call_args.args[1]['text'], text)
        self.assertTrue(self.host.dispatch('/NoW', chat=-555, topic=3))
        self.assertEqual(self.wire.call_args.args[1]['text'], text)
        self.assertEqual(self.wire.call_args.args[1]['message_thread_id'], 3)
        self.assertTrue(self.private(VIEWER, '/now 2h'))
        self.assertEqual(self.wire.call_args.args[1]['text'], text.replace('\n🇮🇩 D1', ''))
        self.db.set_duty(DAY, [])
        self.assertTrue(self.private(VIEWER, '/Now'))
        self.assertEqual(self.wire.call_args.args[1]['text'], booking._stamp_board('Now\n暂无', CLOCK))
        self.wire.reset_mock()
        self.assertFalse(self.private(12, '/now'))
        self.assertFalse(self.private(VIEWER, '/now', **{'from': {'id': OWNER}}))
        self.assertFalse(self.private(VIEWER, '/now', sender_chat={'id': DESK}))
        self.assertFalse(self.private(VIEWER, '/now', **{'from': {'id': VIEWER, 'is_bot': True}}))
        self.assertFalse(self.private(VIEWER, '/now@OtherBot'))
        self.assertFalse(self.private(VIEWER, '/now', edited=True))
        self.wire.assert_not_called()

    def test_now_crossing_shift_boundary_uses_first_duty_day_metadata(self):
        start = CLOCK.replace(hour=2, minute=45)
        boundary = CLOCK.replace(hour=3, minute=0)
        day_after = DAY + timedelta(days=1)
        def post_roster(day, stamp, window, flags):
            self.db.import_duty(day, ['A1'], stamp, 1, stamp, windows={'A1':window},
                                overnight={'A1':(flags, False)})
        post_roster(DAY, 100, (CLOCK, boundary), '🇲🇾🇹🇭')
        self.assertIsNone(self.db.available_code_flags(start, 60))
        self.assertEqual(self.db.available_code_flags(start, 15), [('A1','🇲🇾🇹🇭')])
        post_roster(day_after, 200, (boundary, boundary + timedelta(hours=3)), '🇮🇩')
        self.assertEqual(self.db.available_code_flags(start, 60), [('A1','🇲🇾🇹🇭')])
        self.assertEqual(self.db.available_codes(start, 60), ['A1'])
        post_roster(day_after, 201, (boundary + timedelta(minutes=1), boundary + timedelta(hours=3)), '🇮🇩')
        self.assertEqual(self.db.available_code_flags(start, 60), [])

    def test_bad_viewer_configuration_grants_only_original_owner_access(self):
        with patch.dict(os.environ, {'OVNBOOK_USER_ID': f'{VIEWER},{OWNER}'}):
            host = Host()
            other = booking.install(host, OWNER)
            self.addCleanup(other.close)
            self.assertFalse(host.dispatch('/ovnbook', chat=VIEWER, chat_type='private', **{'from':{'id':VIEWER}}))
            self.assertTrue(host.dispatch('/ovnbook', chat=OWNER, chat_type='private', owner=True))

    def test_reports_paginate_with_complete_rows_and_one_grand_total(self):
        template = dict(start=int(CLOCK.timestamp()),end=int(CLOCK.timestamp())+28800,agent='🐼'*40,
                        origin='',service='package',base=Decimal(120),supplement=Decimal(10),
                        total=Decimal(130),status='')
        orders = [booking.OvernightOrder(codes=(f'T{i}',), **template) for i in range(100)]
        pages = list(booking.overnight_report_pages(DAY, orders))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(p.encode('utf-16-le')) // 2 <= 4096 for p in pages))
        combined='\n'.join(pages)
        for order in orders:
            self.assertEqual(combined.count('\n'+order.codes[0]+' · '), 1)
        self.assertEqual(combined.count('100 单 · 100 个编号 · RM13,000'), 1)
        messages = list(booking.overnight_report_messages(DAY, orders))
        all_buttons = []
        for _, keyboard in messages:
            buttons = [b for row in keyboard['inline_keyboard'] for b in row]
            self.assertTrue(1 <= len(buttons) <= 10)
            all_buttons.extend(buttons)
        self.assertEqual([b['text'] for b in all_buttons],
                         [f'复制表格 {i}/{len(all_buttons)}' for i in range(1, len(all_buttons)+1)])
        copy = ''.join(b['copy_text']['text'] for b in all_buttons)
        self.assertTrue(all(1 <= len(b['copy_text']['text'].encode('utf-16-le'))//2 <= 256 for b in all_buttons))
        copy_rows = list(csv.reader(io.StringIO(copy), strict=True))
        copied_slots = [r[0] for r in copy_rows[1:] if r[0] != '合计']
        self.assertEqual(copied_slots, ['12.15am-8.15am'] * len(orders))
        self.assertEqual(combined.count('12.15am-8.15am'), len(orders))
        for order in orders:
            self.assertEqual(copy.count(','+order.codes[0]+','), 1)

    def test_long_single_arrangement_has_lossless_unicode_continuations(self):
        for service in ['X' * 4200, '🐼' * 2050]:
            with self.subTest(first_character=service[0]):
                order = booking.OvernightOrder(int(CLOCK.timestamp()), int(CLOCK.timestamp())+28800,
                                              'North', '', ('A2',), service, Decimal(7),
                                              Decimal(0), Decimal(7), '')
                pages = list(booking.overnight_report_pages(DAY, [order]))
                self.assertGreater(len(pages), 1)
                self.assertTrue(all(len(p.encode('utf-16-le')) <= 8000 for p in pages))
                self.assertIn('12.15am-8.15am', pages[0])
                copied = ''.join(pages)
                self.assertIn(f'\n{service}\nRM7', copied)
                self.assertEqual(copied.count('1 单 · 1 个编号 · RM7'), 1)
                parts = [b['copy_text']['text'] for _, k in booking.overnight_report_messages(DAY, [order])
                         for row in k['inline_keyboard'] for b in row]
                self.assertTrue(all(1 <= len(part.encode('utf-16-le')) // 2 <= 256 for part in parts))
                self.assertIn(f',{service},7', ''.join(parts))
