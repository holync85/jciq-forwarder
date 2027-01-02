import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import sp_booking_plugin as booking
from test_source_topics import Host, ContinueHandling


NOW = datetime(2028, 2, 10, 18, tzinfo=booking.MYT)
DAY = NOW.date()
STAMP = int(NOW.timestamp())
FEED = -41
FORUM = -42
ROSTER = """📅 10/02/2028
🏩 GRAND JADE CIQ HOTEL
⏰ 11am - 3am
⭐️ ⭐️ ⭐️
M01 🇲🇾 - 🍺
T11 🇲🇾🇹🇭 - ❌
T02 🇹🇭 - 🟢
T03 🇹🇭 - 🟤
T04 🇹🇭 - 🟤
T05 🇹🇭 - 🟢
T06 🇹🇭 - 🍐
T07 🇹🇭 - 🍺
T08 🇹🇭 - 🍺
T09 🇹🇭 - 🍺
T10 🇹🇭 - 🍺
T12 🇹🇭 - 🍺
T13 🇹🇭 - 🍺
====================
🟢 ➖ NO OVN INDIA
😪 ➖ NO OVN
🕰 LATE START WORK 🕰
M01🇲🇾 - 1PM
T02🇹🇭 - 2PM
T05🇹🇭 - 2PM
T12🇹🇭 - 3PM
T11🇲🇾🇹🇭 - 📴OFF"""


class TestOvernight(unittest.TestCase):
    def setUp(self):
        self.db = booking.Ledger(':memory:')
        self.addCleanup(self.db.close)
        self.db.set_roster_feed(FEED, 8, False)
        self.db.add_source(FORUM, topic=3)
        self.send = Mock(spec=booking.Telegram)
        self.bot = booking.BookingBot(self.db, self.send, 81, 'TestBot', clock=lambda: NOW)

    def post(self, text=ROSTER, mid=1, rev=None, chat=FEED):
        message = dict(chat={'id': chat, 'type': 'supergroup'}, date=STAMP+mid, message_id=mid, text=text)
        if rev is not None:
            message['edit_date'] = rev
        return message

    def add_booking(self, code, start, duration, mid):
        self.db.set_route(code, -30)
        result = self.db.reserve(FORUM, mid, code, start, duration, '125', topic=3)
        self.assertEqual(result.status, 'new')

    def test_exact_example_no_destination_route_needed_and_read_only(self):
        self.assertTrue(self.bot.observe_morning(self.post()))
        at23 = NOW.replace(hour=23)
        midnight = at23 + timedelta(hours=1)
        for mid, (code, start) in enumerate([('T03',at23), ('T04',midnight), ('T08',midnight),
                                             ('T10',at23), ('T12',at23)], 30):
            self.add_booking(code, start, 480, mid)
        self.bot.handle(self.post('/ovn@TestBot', chat=-300))
        self.send.send.assert_called_once_with(-300, booking._stamp_board('Ovn list\n🇲🇾 M01\n🇹🇭 T02/T05/T06/T07/T09/T13', NOW), reply_to=1)
        self.assertFalse(self.db.has_source(-300))
        self.assertIsNone(self.db.get_route('M01'))

    def test_list_groups_ready_workers_then_shows_delayed_workers_individually(self):
        self.bot.observe_morning(self.post())
        for mid, name in enumerate(('T03', 'T04', 'T08', 'T10', 'T12'), 130):
            start = NOW.replace(hour=23)
            self.add_booking(name, start, 480, mid)
            row = self.db.lookup(FORUM, mid)
            self.db._db.execute("INSERT INTO booking_attendance VALUES(?,?,?,?)",
                                (row.id, -30, mid + 1000, int(start.timestamp())))
        # Ordinary booking in the shared ledger moves the worker's first overnight start to 01:00.
        self.add_booking('T09', NOW, 420, 140)
        self.bot.handle(self.post('/ovn', chat=-300))
        expected = 'Ovn list\n🇲🇾 M01\n🇹🇭 T02/T05/T06/T07/T13\n🇹🇭 T09👉1am'
        self.send.send.assert_called_once_with(-300, booking._stamp_board(expected, NOW), reply_to=1)
        # Crossing a boundary changes the grouping using the same business day's roster.
        self.bot.now = lambda: NOW + timedelta(hours=7, seconds=42)
        self.bot.handle(self.post('/ovn', chat=-300))
        self.assertEqual(booking._BOARD_FOOTER.sub('', self.send.send.call_args.args[1]), 'Ovn list\n🇲🇾 M01\n🇹🇭 T02/T05/T06/T07/T09/T13')

    def test_delayed_starts_include_late_shift_and_exact_eight_hour_gap(self):
        roster = ROSTER.replace('M01🇲🇾 - 1PM', 'M01🇲🇾 - 12AM').replace('T02🇹🇭 - 2PM', 'T02🇹🇭 - 12AM')
        self.bot.observe_morning(self.post(roster))
        self.add_booking('T05', NOW, 420, 50)
        self.add_booking('T05', NOW + timedelta(hours=15), 60, 51)  # first gap exactly 01:00–09:00
        self.add_booking('T06', NOW, 420, 52)
        self.add_booking('T06', NOW + timedelta(hours=14, minutes=59), 60, 53)
        self.add_booking('T09', NOW, 450, 54)
        self.add_booking('T10', NOW, 360, 55)
        self.add_booking('T12', NOW, 540, 56)  # checkout at 03:00 is too late to open an order
        self.bot.handle(self.post('/OvN', chat=-300))
        lines = booking._BOARD_FOOTER.sub('', self.send.send.call_args.args[1]).splitlines()
        self.assertEqual(lines[-5:], ['🇲🇾 M01👉12am', '🇹🇭 T02👉12am', '🇹🇭 T10👉12am',
                                      '🇹🇭 T05👉1am', '🇹🇭 T09👉1:30am'])
        self.assertNotIn('T06', '\n'.join(lines))
        self.assertNotIn('T12', '\n'.join(lines))
        starts = self.db.overnight_starts(NOW)
        self.assertEqual(self.db.overnight_codes(NOW), [(code, flags) for code, flags, _ in starts])

    def test_before_open_and_subminute_checkout(self):
        self.bot.observe_morning(self.post())
        self.bot.now = lambda: NOW.replace(hour=8)
        self.bot.handle(self.post('/ovn', chat=-300))
        lines = booking._BOARD_FOOTER.sub('', self.send.send.call_args.args[1]).splitlines()
        self.assertTrue(all('👉' in line for line in lines[1:]))
        self.assertIn('🇹🇭 T03👉11am', lines)
        self.assertIn('🇲🇾 M01👉1pm', lines)
        # A non-minute-aligned commitment rounds its checkout up to the next start minute.
        self.add_booking('T03', NOW.replace(second=25), 60, 71)
        by_code = {code:start for code, _, start in self.db.overnight_starts(NOW.replace(second=59))}
        self.assertEqual(by_code['T03'], int((NOW + timedelta(hours=1, minutes=1)).timestamp()))

    def test_delayed_rows_keep_chronological_order_across_all_pages(self):
        start = int((NOW + timedelta(minutes=30)).timestamp())
        codes = [f'T{i}' for i in range(700)]
        rows = [('M01', '🇲🇾', int(NOW.timestamp()))] + [(code, '🇹🇭', start) for code in reversed(codes)]
        with patch.object(self.db, 'overnight_starts', return_value=rows):
            self.bot.show_overnight(self.post('/ovn', chat=-300))
        pages = [call.args[1] for call in self.send.send.call_args_list]
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(p.startswith('Ovn list\n') and len(p.encode('utf-16-le')) <= 2 * 4096 for p in pages))
        lines = [line for page in pages for line in booking._BOARD_FOOTER.sub('', page).splitlines()[1:]]
        self.assertEqual(lines, ['🇲🇾 M01'] + [f'🇹🇭 {code}👉6:30pm' for code in codes])

    def test_boundaries_late_starts_and_occupied_states(self):
        source = ROSTER.replace('M01🇲🇾 - 1PM', 'M01🇲🇾 - 12AM')
        self.bot.observe_morning(self.post(source))
        at23 = NOW.replace(hour=23)
        midnight = at23 + timedelta(hours=1)
        def codes(t):
            return {code for code, flags in self.db.overnight_codes(t)}
        self.add_booking('T02', at23, 60, 20)  # ends exactly at midnight
        self.add_booking('T05', at23 + timedelta(hours=8), 60, 21)  # starts at 07:00
        self.add_booking('T06', at23 + timedelta(hours=6), 60, 22)  # blocks both
        self.add_booking('T08', midnight + timedelta(hours=8), 60, 23)  # starts at 08:00
        self.assertTrue(self.db.claim(self.db.lookup(FORUM,22).id))
        self.db.mark_uncertain(self.db.lookup(FORUM,22).id)
        self.assertTrue({'M01','T02','T05','T08'} <= codes(at23.replace(second=59)))
        self.assertNotIn('T06', codes(at23))
        self.assertNotIn('T05', codes(at23.replace(minute=1)))
        self.assertTrue({'M01','T02','T08'} <= codes(midnight.replace(second=59)))
        self.assertIn('T02', codes(midnight + timedelta(minutes=1)))
        self.assertNotIn('T08', codes(midnight + timedelta(minutes=1)))
        self.db.cancel(self.db.lookup(FORUM,22).id)
        self.assertIn('T06', codes(NOW))

    def test_start_at_two_am_and_checkout_against_next_morning_bookings(self):
        self.bot.observe_morning(self.post())
        two_am = NOW + timedelta(hours=8)
        ten_am = two_am + timedelta(hours=8)
        self.add_booking('T02', NOW, 480, 30)
        self.add_booking('T02', ten_am, 60, 31)
        self.add_booking('T03', NOW, 480, 32)
        self.add_booking('T03', ten_am - timedelta(minutes=1), 60, 33)
        self.add_booking('T04', NOW, 540, 34)  # ends at closing
        for moment in [NOW, two_am]:
            codes = {code for code, _ in self.db.overnight_codes(moment)}
            self.assertIn('T02', codes)
            self.assertNotIn('T03', codes)
            self.assertNotIn('T04', codes)
        self.assertNotIn(('T02', '🇹🇭'), self.db.overnight_codes(two_am + timedelta(minutes=1)))

    def test_multiple_short_gaps_and_merged_intervals_do_not_add_up(self):
        self.bot.observe_morning(self.post())
        for mid, (start, minutes) in enumerate([
            (NOW, 60), (NOW + timedelta(hours=2), 120), (NOW + timedelta(hours=4), 60),
            (NOW + timedelta(hours=7), 75), (NOW + timedelta(hours=15), 120),
        ], 40):
            self.add_booking('T03', start, minutes, mid)
        self.assertNotIn(('T03', '🇹🇭'), self.db.overnight_codes(NOW))
        self.db.cancel(self.db.lookup(FORUM, 44).id)
        self.assertIn(('T03', '🇹🇭'), self.db.overnight_codes(NOW))

    def test_hotel_clock_limits_staff_hours_and_new_day_rollover(self):
        source = ROSTER.replace('11am - 3am', '9am - 4am')
        self.bot.observe_morning(self.post(source))
        before_open = NOW.replace(hour=9)
        self.add_booking('T03', NOW, 540, 50)  # from 11am to 6pm gives only seven hours
        self.add_booking('M01', NOW.replace(hour=19, minute=30), 450, 51)
        self.add_booking('T04', NOW.replace(hour=19, minute=30), 450, 52)
        codes = {code for code, _ in self.db.overnight_codes(before_open)}
        self.assertNotIn('T03', codes)
        self.assertNotIn('M01', codes)  # starts at 1pm
        self.assertIn('T04', codes)
        before_close = NOW + timedelta(hours=8, minutes=59)
        self.assertIn(('T02', '🇹🇭'), self.db.overnight_codes(before_close))
        at_close = before_close + timedelta(minutes=1)
        self.assertIsNone(self.db.overnight_codes(at_close))
        self.bot.observe_morning(self.post(source.replace('10/02', '11/02'), mid=2))
        self.assertIn(('T03', '🇹🇭'), self.db.overnight_codes(at_close))

    def test_worker_closing_is_exclusive_when_earlier_than_the_hotel(self):
        self.bot.observe_morning(self.post(ROSTER.replace('11am - 3am', '11am - 2am')))
        two_am = NOW + timedelta(hours=8)
        self.assertIn(('T02', '🇹🇭'), self.db.overnight_codes(two_am - timedelta(minutes=1)))
        self.assertEqual(self.db.overnight_codes(two_am), [])

    def test_exact_flags_natural_order_and_eligibility(self):
        text = ROSTER.replace('T02 🇹🇭 - 🟢', 'T02 🇹🇭 - NO OVN INDIA')\
                     .replace('T03 🇹🇭 - 🟤', 'T03 🇹🇭 - NO OVN / RM200')\
                     .replace('T04 🇹🇭 - 🟤', 'T04 🇹🇭 - 😪')\
                     .replace('T07 🇹🇭 - 🍺', 'T07 🇹🇭 - FULL')\
                     .replace('M01 🇲🇾 - 🍺', 'M01 🇲🇾 - 🍺\n10 🇳🇿🇮🇪 - 🍺\n2 🇳🇿 🇮🇪 - 🍺\nAC 🇬🇧 - 🟠')
        self.bot.observe_morning(self.post(text))
        self.bot.handle(self.post('/ovn', chat=-500))
        output=booking._BOARD_FOOTER.sub('', self.send.send.call_args.args[1]).splitlines()
        self.assertEqual(output[:4], ['Ovn list', '🇲🇾 M01','🇬🇧 AC','🇳🇿🇮🇪 2/10'])
        self.assertIn('T02',output[4])
        for code in ('T03','T04','T07','T11'):
            self.assertNotIn(code, output[4])

    def test_compact_refresh_invalidation_and_stale_post(self):
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.bot.observe_morning(self.post())
        self.db.set_route('M01', -30)
        self.db.set_route('T02', -31)
        self.db.set_route('NEW', -32)
        self.bot.observe_morning(self.post('上班名单：M01、T02', mid=2))
        self.assertCountEqual(self.db.overnight_codes(NOW), [('T02','🇹🇭'),('M01','🇲🇾')])
        self.bot.observe_morning(self.post('上班名单：NEW、M01', mid=3))
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.assertFalse(self.bot.observe_morning(self.post()))
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.bot.observe_morning(self.post(mid=4))
        self.bot.observe_morning(self.post('撤回名单', mid=4, rev=STAMP+8))
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.bot.observe_morning(self.post('上班名单：无人上班',mid=5))
        self.assertEqual(self.db.overnight_codes(NOW), [])

    def test_backfill_only_the_exact_existing_cursor_and_windows(self):
        hotel = booking.parse_hotel(ROSTER)
        self.db.import_duty(DAY, list(hotel.windows), STAMP+1, 1, STAMP+1,
                            source_chat=FEED, windows=hotel.windows, check_feed=True)
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.assertFalse(self.bot.observe_morning(self.post(chat=OTHER_FEED)))
        changed = ROSTER.replace('M01🇲🇾 - 1PM','M01🇲🇾 - 2PM')
        self.assertFalse(self.bot.observe_morning(self.post(changed)))
        self.assertIsNone(self.db.overnight_codes(NOW))
        self.assertTrue(self.bot.observe_morning(self.post()))
        self.assertFalse(self.bot.observe_morning(self.post()))
        self.assertIn(('T02','🇹🇭'), self.db.overnight_codes(NOW))

    def test_current_topic_and_other_bot_suffix(self):
        host = Host()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'BOOKING_DB': str(Path(tmp) / 'test.db')
        }), patch.dict(sys.modules, {
            'telebot.handler_backends':SimpleNamespace(ContinueHandling=ContinueHandling)
        }), patch.object(booking, 'Telegram', autospec=True) as telegram:
            db = booking.install(host, owner_id=81)
            self.addCleanup(db.close)
            client = telegram.return_value
            client.send.return_value = 12
            self.assertTrue(host.dispatch('/ovn@TestBot', topic=51))
            self.assertEqual(client.send.call_args.kwargs, {'reply_to':1, 'message_thread_id':51})
            self.assertIn('尚未录入', client.send.call_args.args[1])
            self.assertFalse(host.dispatch('/ovn@OtherBot',topic=51))
            self.assertFalse(host.dispatch('/ovn',chat_type='private',chat=99))
            self.assertFalse(host.dispatch('/agenda M01',topic=51))

    def test_overnight_order_suffixes(self):
        for line in ('T08 12am 125 8h OVN', 'T08 12am 125 OVN 8jam'):
            with self.subTest(line=line):
                order = booking.parse_order(line, NOW)
                self.assertEqual(order.minutes, 480)
                self.assertEqual(order.start, NOW.replace(hour=0) + timedelta(days=1))


OTHER_FEED = -44
