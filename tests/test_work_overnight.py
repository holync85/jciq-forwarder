import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_overlap_boards import assert_room_notice
import sp_booking_plugin as booking
from test_source_topics import ContinueHandling, Host


NOW = datetime(2028, 2, 10, 19, 18, tzinfo=booking.MYT)
CONFIRMATION = 'Night Desk\nT71\nOVN 12h4s\nRM400+20车费\n10点送到中心广场'
GROUP = -16
SOURCE = -17


class TestWorkOvernight(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {'BOOKING_DB': str(Path(tmp.name) / 'book.db')}).start()
        patch.dict(sys.modules, {'telebot.handler_backends':
                                 SimpleNamespace(ContinueHandling=ContinueHandling)}).start()
        patch('test_source_topics.datetime', wraps=datetime).start().now.return_value = NOW
        patch.object(booking, 'datetime', wraps=datetime).start().now.return_value = NOW
        self.wire = patch.object(booking.Telegram, '_call', return_value={'message_id': 321}).start()
        self.host = Host()
        self.db = booking.install(self.host, owner_id=81)
        self.addCleanup(self.db.close)
        self.db.set_route('T71', GROUP)
        self.db.add_source(SOURCE)
        self.translated = []
        self.host.message_handler(func=lambda m: True)(lambda m: self.translated.append(m.json['text']))

    def original(self, text=CONFIRMATION, mid=3, chat=GROUP, **fields):
        self.host.dispatch(text, chat=chat, mid=mid, forum=False, **fields)

    def report(self):
        return self.db.overnight_orders(NOW.date())

    def count(self):
        return self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0]

    def test_agent_label_and_compact_time_update_availability_and_keep_original_id(self):
        self.db.set_route('977', GROUP)
        posted = NOW.replace(hour=20, minute=55)
        starts = posted.replace(hour=21, minute=15)
        ends = starts + timedelta(hours=1)
        stamp = int(posted.timestamp())
        self.db.import_duty(posted.date(), ['977'], stamp, 1, stamp)
        text = 'Mic\n977 915pm 250'
        with patch('test_source_topics.datetime') as clock:
            clock.now.return_value = posted
            self.original(text, mid=20)
            self.original(text, mid=20)
        self.original('Now up', mid=21, reply_to_message={'message_id': 20, 'text': text})
        self.original('In 3 250', mid=22)
        self.assertEqual(self.count(), 1)
        row = self.db.lookup(GROUP, 20)
        self.assertEqual((row.start, row.end, row.amount), (starts, ends, '250'))
        self.assertEqual(self.db.available_codes(starts + timedelta(minutes=3), 60), [])
        self.assertEqual(self.db.available_codes(ends, 60), ['977'])
        self.assertEqual(self.translated[:2], [text, text])
        self.original('cc', mid=23, reply_to_message={'message_id': 20, 'chat': {'id': GROUP}})
        self.assertEqual(self.db.available_codes(starts + timedelta(minutes=3), 60), ['977'])

    def test_compact_clock_validates_hour_minutes_and_midnight(self):
        for clock, day, hour, minute in [('915pm', 0, 21, 15), ('1030PM', 0, 22, 30),
                                         ('1215am', 1, 0, 15), ('100 am', 1, 1, 0)]:
            with self.subTest(clock=clock):
                order = booking.parse_order(f'T71 {clock} 250 2h', NOW)
                self.assertEqual(order.start, (NOW + timedelta(days=day)).replace(hour=hour, minute=minute))
                self.assertEqual(order.minutes, 120)
        for clock in ['960pm', '1330pm', '000am']:
            with self.subTest(clock=clock), self.assertRaises(booking.OrderError):
                booking.parse_order(f'T71 {clock} 250', NOW)
        for msg in ['Mic?\nT71 915pm 250', 'quote\nT71 915pm 250', 'Mic\nT71 915pm 250\nT71 11pm 300',
                    'Mic\nT71 915 250', 'Mic\nT72 915pm 250']:
            with self.subTest(msg=msg):
                self.original(msg)
                self.assertEqual(self.count(), 0)

    def test_direct_booking_updates_both_reports_and_reaches_translation(self):
        begin = datetime.combine(NOW.date(), datetime.min.time(), booking.MYT)
        window = (begin + timedelta(hours=11), begin + timedelta(hours=27))
        self.db.import_duty(NOW.date(), ['T71'], int(NOW.timestamp()), 1, int(NOW.timestamp()),
                            windows={'T71':window}, overnight={'T71':('🇹🇭', True)})
        self.assertEqual(self.db.overnight_codes(NOW), [('T71', '🇹🇭')])
        self.original()
        self.original()
        self.original(mid=4)
        self.assertEqual(self.translated, [CONFIRMATION] * 3)
        self.wire.assert_not_called()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.db.overnight_codes(NOW), [])
        self.assertEqual(self.db.available_codes(NOW, 60), ['T71'])
        self.assertEqual(self.db.available_codes(NOW.replace(hour=22, minute=0), 60), [])
        report, = self.report()
        self.assertEqual((report.codes, report.agent, report.service, report.base, report.supplement, report.total),
                         (('T71',), 'Night Desk', 'OVN 12H 4S；送到中心广场；附加为车费', 400, 20, 420))
        self.assertEqual(datetime.fromtimestamp(report.start, booking.MYT), NOW.replace(hour=22, minute=0))
        self.assertEqual(datetime.fromtimestamp(report.end, booking.MYT),
                         (NOW + timedelta(days=1)).replace(hour=10, minute=0))

    def test_requires_direct_human_correct_route_and_commitment(self):
        for extra in ({'via_bot':{'id':5}}, {'from':{'id':7,'is_bot':True}}, {'sender_chat':{'id':GROUP}},
                      {'forward_origin':{'type':'user'}}, {'forward_date':123}, {'is_automatic_forward':True},
                      {'external_reply':{'origin':{}}}, {'chat':-20}):
            self.original(**extra)
        for suffix in ('？', ' 客人已取消', ' 待确认', ' price quote'):
            self.original(CONFIRMATION + suffix)
        self.assertEqual(self.count(), 0)
        self.wire.assert_not_called()
        self.original(CONFIRMATION.replace('T71', 'T99'))
        self.assertIn('does not match this work group', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.count(), 0)

    def test_time_resolution_uses_original_message_and_duty_day(self):
        for clock, posted, date_offset, hour, minute in (
            ('晚上12点', NOW, 1, 0, 0), ('12am', NOW, 1, 0, 0), ('22:30', NOW, 0, 22, 30),
            ('2点半', (NOW + timedelta(days=1)).replace(hour=1), 1, 2, 30),
        ):
            with self.subTest(clock=clock):
                result = booking.parse_work_overnight(CONFIRMATION.replace('10点', clock).splitlines(), posted)
                self.assertEqual(result.start, (NOW + timedelta(days=date_offset)).replace(hour=hour, minute=minute))
        for clock, posted in [('1点', NOW.replace(hour=11)), ('22:00', NOW.replace(hour=23)),
                              ('03:00', NOW), ('25:00', NOW), ('12:75', NOW), ('2点', NOW.replace(hour=2, minute=1))]:
            with self.subTest(clock=clock, posted=posted):
                with self.assertRaises(booking.OrderError):
                    booking.parse_work_overnight(CONFIRMATION.replace('10点', clock).splitlines(), posted)

    def test_already_recorded_sp_ovn_gains_details_and_replay_after_release_keeps_it_cancelled(self):
        self.host.dispatch('/record T71 10pm 420 12h OVN', chat=SOURCE, owner=True, forum=False)
        booking_id = self.db.lookup(SOURCE, 1).id
        self.original()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.report()[0].supplement, 20)
        self.original(mid=4)
        self.assertTrue(self.db.cancel(booking_id))
        self.original(mid=4)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.report(), [])

    def test_overlapping_ordinary_order_stays_intact_and_conflict_does_not_revive(self):
        self.host.dispatch('/record T71 11pm 7 1h', chat=SOURCE, owner=True, forum=False)
        self.original()
        assert_room_notice(self, NOW, GROUP, 60, 'T71')
        self.assertEqual(self.count(), 2)
        self.original('cc', mid=400)
        self.original()
        self.assertEqual(self.report(), [])
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.db.lookup(SOURCE, 1).state, 'sent')
        self.assertEqual(self.db.lookup(GROUP, 3).state, 'cancelled')

    def test_existing_commercial_detail_matches_repost_with_spacing_and_capitalization(self):
        self.host.dispatch('/record T71 10pm 420 12h OVN', chat=SOURCE, owner=True, forum=False)
        bid = self.db.lookup(SOURCE, 1).id
        service = 'OVN 12H 4S；送到中心 Hall；附加为车费'
        with self.db._write() as cn:
            cn.execute('INSERT INTO ovn_orders VALUES (?,?,?,?,?,?,?,?)',
                       ('sample-import', NOW.date().isoformat(), 'Night Desk', 'manual', service, 400, 20, 420))
            cn.execute('INSERT INTO ovn_order_members VALUES(?,?)', (bid, 'sample-import'))
        self.wire.reset_mock()
        repost = CONFIRMATION.replace('中心广场', '中心hall').replace('车费', 'transport')
        self.original(repost)
        self.original(repost)
        self.wire.assert_not_called()
        self.assertTrue(self.db.has_work_confirmation(GROUP, 3))
        self.assertEqual(self.report()[0].service, service)
        self.original(repost.replace('transport', ''), mid=4)
        self.assertIn('already has a booking', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.db.cancel(bid))
        self.original(repost)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.report(), [])

    def test_edit_of_confirmed_order_updates_amount_on_the_same_booking(self):
        self.original()
        self.original(text=CONFIRMATION.replace('400','800'), edited=True)
        self.assertIn('Booking updated:', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.report()[0].total, 820)
        self.assertEqual(self.count(), 1)

    def test_work_ordinary_default_and_explicit_duration_are_not_overnight_orders(self):
        self.db.set_default(90, 'T71')
        self.original('t71 12am RM250')
        first = self.db.lookup(GROUP, 3)
        midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0)
        self.assertEqual((first.start, first.end, first.state), (midnight, midnight + timedelta(hours=1), 'sent'))
        self.assertEqual(self.translated, ['t71 12am RM250'])
        self.wire.assert_not_called()
        for mid, suffix in [(4, '2h'), (5, '2小时')]:
            self.original(f'T71 2028-02-{mid+8} 12am 250 {suffix}', mid=mid)
            row = self.db.lookup(GROUP, mid)
            self.assertEqual(row.end - row.start, timedelta(hours=2))
            self.assertEqual(self.db.overnight_orders(row.start.date() - timedelta(days=1)), [])
        window = (NOW, midnight + timedelta(hours=3))
        self.db.import_duty(NOW.date(), ['T71'], int(NOW.timestamp()), 1, int(NOW.timestamp()),
                            windows={'T71':window}, overnight={'T71':('🇹🇭',True)})
        self.assertEqual(self.db.available_codes(midnight - timedelta(hours=1), 60), ['T71'])
        self.assertEqual(self.db.available_codes(midnight, 60), [])
        self.assertEqual(self.db.overnight_starts(NOW), [('T71', '🇹🇭', int(first.end.timestamp()))])
        self.assertEqual(self.report(), [])

    def test_work_ordinary_filters_messages_and_uses_room_in_dual_role(self):
        self.db.set_route('T72', -18)
        for extra in ({'sender_chat':{'id':GROUP}}, {'from':{'id':3,'is_bot':True}},
                      {'sender_business_bot':{'id':7}}, {'via_bot':{'id':7}},
                      {'forward_origin':{'type':'user'}}, {'is_automatic_forward':True}):
            self.original('T71 12am 250', **extra)
        for text in ('T71 12am 250？', '取消 T71 12am 250', 'T71 12am 250 报价', 'T71 12am 250 8h OVN'):
            self.original(text)
        self.original('T71 12am 250', chat=-44)
        self.assertEqual(self.count(), 0)
        self.wire.assert_not_called()
        self.original('T72 12am 250', mid=5)
        self.assertEqual(self.db.lookup(GROUP, 5).amount, '')
        self.db.add_source(GROUP, topic=4)
        self.original('T71 1am 250', mid=6, topic=4)
        self.assertEqual(self.db.lookup(GROUP, 6).target_chat, GROUP)
        self.original('T72 2am 250', mid=7, topic=4)
        later = self.db.lookup(GROUP, 7)
        self.assertEqual((later.target_chat, later.code, later.amount), (GROUP, 'T71', ''))
        self.wire.assert_not_called()

    def test_sp_order_is_silent_and_blocks_one_hour_in_both_groups(self):
        # A plain SP booking has no target message. A later native copy anchors cancellation.
        self.db.set_route('977', GROUP)
        posted = NOW.replace(hour=13, minute=18)
        booking.datetime.now.return_value = posted
        self.db.import_duty(posted.date(), ['977'], int(posted.timestamp()), 1, int(posted.timestamp()))
        start = posted.replace(minute=45)
        patch('test_source_topics.datetime', wraps=datetime).start().now.return_value = posted
        order = '977 145pm 250'
        self.original(order, mid=22, chat=SOURCE)
        row = self.db.lookup(SOURCE, 22)
        self.assertEqual((row.start, row.end, row.state, row.target_message),
                         (start, start + timedelta(hours=1), 'sent', None))
        self.assertEqual(self.db.available_codes(start, 60), [])
        self.original(order, mid=22, chat=SOURCE)
        self.original(order, mid=39)
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.db.has_work_confirmation(GROUP, 39))
        self.wire.assert_not_called()
        self.original('cc', mid=40, reply_to_message={'message_id': 39, 'chat': {'id': GROUP}})
        self.assertEqual(self.db.available_codes(start, 60), ['977'])

    def test_work_ordinary_reconciles_preexisting_operator_marker_and_future_sp_event(self):
        midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0)
        with self.db._write() as cn:
            cn.execute("INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,target_chat,state) "
                       "VALUES(?,?,?,?,?,?,?,'sent')", (GROUP,-101,'T71',int(midnight.timestamp()),
                                                       int(midnight.timestamp())+3600,'250',GROUP))
        original = self.db.lookup(GROUP, -101)
        self.original('T71 12am 250.00', mid=11)
        self.assertTrue(self.db.has_work_confirmation(GROUP, 11))
        self.wire.assert_not_called()
        self.original('T71 12am 250', mid=12, chat=SOURCE)
        self.wire.assert_not_called()
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.db.cancel(original.id))
        self.original('T71 12am 250.00', mid=11)
        self.original('T71 12am 250', mid=12, chat=SOURCE)
        self.assertEqual(self.count(), 1)
        self.original('T71 12am 250', mid=13)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.db.lookup(GROUP,13).state, 'sent')

    def test_worker_match_on_active_sp_reservation_and_later_conflict_replay(self):
        self.original('T71 12am 250', mid=11, chat=SOURCE)
        first = self.db.lookup(SOURCE, 11)
        self.wire.reset_mock()
        self.original('T71 12am 250', mid=12)
        self.wire.assert_not_called()
        # A repost in a second SP can use the exact work-confirmed reservation.
        self.db.add_source(-42)
        self.original('T71 12am 250', mid=15, chat=-42)
        self.wire.assert_not_called()
        self.original('T71 12am 250 2h', mid=13)
        assert_room_notice(self, NOW, GROUP, 60, 'T71')
        self.assertEqual(self.count(), 2)
        self.original('new', mid=400)
        self.assertTrue(self.db.cancel(first.id))
        self.original('T71 12am 250', mid=12)
        self.original('T71 12am 250 2h', mid=13)
        self.original('T71 12am 250', mid=15, chat=-42)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.db.lookup(GROUP,13).state, 'sent')
        self.assertEqual(self.db.get(first.id).state, 'cancelled')

    def test_matching_worker_confirmation_while_sp_delivery_is_in_flight(self):
        midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0)
        result = self.db.reserve(SOURCE, 8, 'T71', midnight, 60, '250')
        self.assertTrue(self.db.claim(result.booking.id))
        self.original('T71 12am 250')
        self.assertFalse(self.db.mark_rejected(result.booking.id))
        self.assertFalse(self.db.mark_uncertain(result.booking.id))
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.db.get(result.booking.id).state, 'sent')
        self.assertEqual(self.report(), [])
