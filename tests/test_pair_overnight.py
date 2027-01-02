import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from test_overlap_boards import assert_room_notice
import sp_booking_plugin as booking
import test_work_overnight as work
from test_source_topics import Host, ContinueHandling


ROOM2 = -29
BRIEF = 'Desk B\nBook T71 T72 ovn 12hrs 11pm'
DETAIL = 'T71 & T72\nOutcall overnight 12hrs4s\n\n11pm send\nMeeting hall\n120+150+8=278\n\n🐼 Name @team'
EVENT = work.NOW.replace(hour=20,minute=28)


def mention_fields(text=DETAIL):
    prefix = text.index('🐼')
    return {'entities':[{'type':'text_mention','offset':len(text[:prefix].encode('utf-16-le')) // 2,
                         'length':len('🐼 Name'.encode('utf-16-le')) // 2}]}


class PairTest(unittest.TestCase):
    original = work.TestWorkOvernight.original
    report = work.TestWorkOvernight.report

    def setUp(self):
        work.TestWorkOvernight.setUp(self)
        self.db.set_route('T72', ROOM2)
        self.day = work.NOW.date()
        self.at23 = work.NOW.replace(hour=23,minute=0)
        window = (work.NOW.replace(hour=11,minute=0), self.at23 + timedelta(hours=4))
        self.db.import_duty(self.day,['T71','T72'],100,1,100,windows=dict.fromkeys(('T71','T72'),window),
                            overnight=dict.fromkeys(('T71','T72'),('🇹🇭',True)))

    def cancel(self, chat, target, mid):
        self.original('cc', mid=mid, chat=chat, reply_to_message={'chat':{'id':chat},'message_id':target})

    def test_pending_fee_in_report_then_single_price_across_four_native_anchors(self):
        self.original(BRIEF, mid=1)
        self.original(BRIEF+'\nHold',chat=ROOM2,mid=2)
        pending, = self.report()
        self.assertIsNone(pending.total)
        self.assertEqual(pending.agent,'Desk B')
        self.assertEqual(pending.codes,('T71','T72'))
        self.assertIn('金额待补',next(booking.overnight_report_pages(self.day,[pending])))
        self.assertNotIn('RM0',next(booking.overnight_report_pages(self.day,[pending])))
        self.assertEqual(self.db.overnight_codes(EVENT),[])
        self.assertEqual(self.db.available_codes(self.at23,60),[])
        self.original(DETAIL, mid=3, **mention_fields())
        self.original(DETAIL, chat=ROOM2, mid=4, **mention_fields())
        self.original(DETAIL, mid=3, **mention_fields())
        pair, = self.report()
        self.assertEqual((pair.agent,pair.base,pair.supplement,pair.total),('Desk B',270,8,278))
        self.assertEqual(pair.end - pair.start, 12 * 3600)
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0],2)
        for group,mid in ((work.GROUP,1),(ROOM2,2),(work.GROUP,3),(ROOM2,4)):
            self.assertTrue(self.db.has_work_confirmation(group,mid))
        self.cancel(ROOM2,4,11)
        self.assertEqual(self.report()[0].codes,('T71',))
        self.assertIn('The other codes on this booking are still reserved',self.wire.call_args.args[1]['text'])
        self.cancel(work.GROUP,1,12)
        self.assertEqual(self.report(),[])

    def test_detail_before_brief_conflicting_allocations_and_atomic_failure(self):
        self.original(DETAIL, mid=3, **mention_fields())
        self.assertFalse(self.report()[0].agent)
        self.original(BRIEF+'\nHold',chat=ROOM2,mid=2)
        self.assertEqual(self.report()[0].agent,'Desk B')
        changed = DETAIL.replace('120+150','130+140')
        self.original(changed,mid=4,**mention_fields(changed))
        self.assertIn('do not match',self.wire.call_args.args[1]['text'])
        self.cancel(work.GROUP,3,10)
        self.cancel(ROOM2,2,11)
        self.original('T72 11pm 27 2h',chat=ROOM2,mid=99)
        self.original(BRIEF,mid=500)
        assert_room_notice(self, EVENT, ROOM2, 120, 'T72')
        self.assertEqual(self.db.available_codes(self.at23,60),[])
        pending, = self.report()
        self.assertCountEqual(pending.codes, ['T71','T72'])
        self.assertEqual(self.db.lookup(ROOM2,99).state, 'sent')

    def test_pending_conflict_does_not_overwrite_and_late_detail_cannot_revive_cancelled_members(self):
        self.original(BRIEF,mid=10)
        self.original(BRIEF+'\nHold',mid=11,chat=ROOM2)
        self.original('T71 11pm 120 12h',mid=13)
        assert_room_notice(self, EVENT, work.GROUP, 720, 'T71')
        ordinary = self.db.lookup(work.GROUP,13)
        self.assertEqual(ordinary.state, 'sent')
        self.cancel(work.GROUP,10,20)
        self.assertIn('The other codes on this booking are still reserved',self.wire.call_args.args[1]['text'])
        self.original(DETAIL,mid=14,chat=ROOM2,**mention_fields())
        self.assertEqual(self.report()[0].codes,('T72',))
        self.cancel(ROOM2,11,21)
        self.original(DETAIL,mid=15,**mention_fields())
        self.assertIn('was released',self.wire.call_args.args[1]['text'])
        self.assertEqual(self.report(),[])
        self.original(BRIEF,mid=16)
        self.assertIsNone(self.report()[0].total)
        self.assertEqual(self.db.get(ordinary.id).state, 'sent')

    def test_preparation_time_applies_only_to_active_overnight_bookings(self):
        at = self.at23 - timedelta(minutes=75)
        self.original(BRIEF,mid=1)
        self.original(BRIEF+'\nHold',chat=ROOM2,mid=2)
        self.assertEqual(self.db.available_codes(at,60),['T71','T72'])
        self.assertEqual(self.db.available_codes(at+timedelta(minutes=1),60),[])
        self.assertEqual(self.db.available_codes(at,120),[])  # existing true interval overlap
        self.cancel(work.GROUP,1,10)
        self.assertEqual(self.db.available_codes(at+timedelta(minutes=1),60),['T71'])
        self.original(DETAIL,chat=ROOM2,mid=3,**mention_fields())
        self.assertEqual(self.db.available_codes(at+timedelta(minutes=1),60),['T71'])
        self.cancel(ROOM2,2,11)
        tag = self.db.reserve(work.SOURCE, 27, 'T72', self.at23 + timedelta(hours=1), 480, '9', overnight=True)
        midnight = self.at23 + timedelta(hours=1)
        self.assertEqual(self.db.available_codes(midnight-timedelta(minutes=75),60),['T71','T72'])
        self.assertEqual(self.db.available_codes(midnight-timedelta(minutes=74),60),['T71'])
        self.assertTrue(self.db.claim(tag.booking.id))
        self.assertTrue(self.db.mark_rejected(tag.booking.id))
        self.db.reserve(work.SOURCE,28,'T72',midnight,60,'9')
        self.assertEqual(self.db.available_codes(midnight-timedelta(minutes=74),60),['T71','T72'])

    def test_times_and_now_leave_fifteen_minutes_after_the_requested_duration(self):
        self.original(BRIEF, mid=1)
        available = '🇹🇭 T71/T72'
        for hour, minute, clock, duration, expected in (
            (20, 45, '8.45pm', ' 2h', available),
            (20, 46, '8.46pm', ' 2小时', '暂无'),
            (21, 45, '9.45pm', '', available),
            (21, 46, '9.46pm', '', '暂无'),
            (22, 15, '10.15pm', ' 30min', available),
            (22, 16, '10.16pm', ' 30min', '暂无'),
        ):
            booking.datetime.now.return_value = self.at23.replace(hour=hour, minute=minute)
            for cmd in ('/times ' + clock + duration, '/now' + duration):
                with self.subTest(cmd=cmd, clock=clock):
                    self.original(cmd, chat=work.SOURCE, mid=None)
                    body = booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])
                    available_rows, _, booked = body.partition('\n\nOVN Booking\n')
                    self.assertEqual(available_rows.splitlines()[1:], [expected])
                    self.assertEqual(booked.splitlines(), ['T71👉11pm', 'T72👉11pm'] if cmd.startswith('/now') else [])

    def test_ordinary_booking_allows_a_query_ending_at_its_start(self):
        self.original('T71 11pm 30', mid=1)
        for clock, expected in (('9pm', ['🇹🇭 T71/T72']), ('9.01pm', ['🇹🇭 T72', '🇹🇭 T71👉12am'])):
            with self.subTest(clock=clock):
                self.original('/times ' + clock + ' 2h', chat=work.SOURCE, mid=None)
                body = booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])
                self.assertEqual(body.splitlines()[1:], expected)

    def test_bad_arithmetic_forwards_and_unbound_routes_never_acquire_one_seat(self):
        self.original(BRIEF,mid=1,forward_origin={'type':'user'})
        self.original(DETAIL,mid=2,**{'from':{'id':8,'is_bot':True}},**mention_fields())
        self.original(DETAIL.replace('=278','=999'),mid=3,**mention_fields())
        self.assertIn('total',self.wire.call_args.args[1]['text'])
        self.original(BRIEF+'\nSomething else',mid=4)
        self.assertIn('not recorded',self.wire.call_args.args[1]['text'])
        self.db.unbind('T72')
        self.original(BRIEF,mid=5)
        self.assertIn('linked',self.wire.call_args.args[1]['text'])
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0],0)


def prepared_board(message):
    board = message._prepared_booking.board
    page = board[2][0] if board else None
    return page[0] if isinstance(page, tuple) else page


class ReverseDeliveryHost(Host):
    def process_new_updates(self, updates):
        self.snapshots = {}
        for update in reversed(updates):
            msg = update.message
            self.snapshots[msg.json["message_id"]] = prepared_board(msg)
            for predicate, handler in self.handlers:
                if predicate(msg) and not isinstance(handler(msg), ContinueHandling):
                    break


class OrderedTest(unittest.TestCase):
    def test_batch_queries_see_sp_reservation_immediately_without_forwarding(self):
        work.TestWorkOvernight.setUp(self)
        import os
        with patch.dict(os.environ,{'BOOKING_DB':self.db._db.execute('PRAGMA database_list').fetchone()[2]}):
            host = ReverseDeliveryHost()
            shared = booking.install(host,owner_id=81)
        self.addCleanup(shared.close)
        shared.set_route('T72',ROOM2)
        opens = EVENT.replace(hour=11,minute=0)
        bounds = (opens,opens+timedelta(hours=16))
        shared.import_duty(EVENT.date(),['T71','T72'],100,1,100,windows=dict.fromkeys(('T71','T72'),bounds),
                           overnight=dict.fromkeys(('T71','T72'),('🇹🇭',True)))
        def update(n,text,group,**extra):
            return SimpleNamespace(update_id=n,message=SimpleNamespace(content_type='text',json={
                'chat':{'id':group,'type':'supergroup' if group < 0 else 'private'},'message_id':n,
                'date':int(EVENT.timestamp()),'text':text,'from':{'id':81},**extra}))
        updates = [update(1,'/ovn',work.SOURCE),update(2,BRIEF,work.GROUP),update(3,'/ovn',work.SOURCE),
                   update(4,'/ovnbook',81),update(5,DETAIL,ROOM2,**mention_fields()),update(6,'/ovnbook',81),
                   update(7,'T71 9pm 9',work.SOURCE),update(8,'/times 9pm',work.SOURCE)]
        host.process_new_updates(updates)
        by_mid = {p['reply_parameters']['message_id']:p['text'] for call in self.wire.call_args_list
                  for p in [call.args[1]] if 'reply_parameters' in p}
        self.assertNotIn(1, by_mid)
        self.assertEqual(host.snapshots[1], 'Ovn list\n🇹🇭 T71/T72')
        self.assertEqual(booking._BOARD_FOOTER.sub('', by_mid[3]), 'Ovn list\n暂无\n\nOVN Booking\nT71👉11pm\nT72👉11pm')
        self.assertNotIn(4, by_mid)
        self.assertIn('金额待补', host.snapshots[4])
        self.assertIn('RM278',by_mid[6])
        self.assertEqual(booking._BOARD_FOOTER.sub('', by_mid[8]), 'Times 9pm\n🇹🇭 T72')
        self.assertNotIn(7, by_mid)
        self.assertTrue(all('reply_parameters' in call.args[1] for call in self.wire.call_args_list))
        row = shared.lookup(work.SOURCE, 7)
        self.assertEqual((row.state, row.target_message), ('sent', None))
