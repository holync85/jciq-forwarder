import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
        self.assertIn('绑定不符', self.wire.call_args.args[1]['text'])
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
        self.assertIn('已有预约', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.report(), [])
        self.assertTrue(self.db.cancel(self.db.lookup(SOURCE, 1).id))
        self.wire.reset_mock()
        self.original()
        self.wire.assert_not_called()
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.report(), [])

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
        self.assertIn('已有预约', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.db.cancel(bid))
        self.original(repost)
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.report(), [])

    def test_edit_of_confirmed_order_requests_review_without_mutating_amount(self):
        self.original()
        self.original(text=CONFIRMATION.replace('400','800'), edited=True)
        self.assertIn('编辑消息不会改动预约', self.wire.call_args.args[1]['text'])
        self.assertEqual(self.report()[0].total, 420)
