import unittest

from test_overlap_boards import assert_room_notice
import sp_booking_plugin as booking
import test_mirror_wait as mirror
from test_work_extension import at


class JointOutcallTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    text = "10/2 星期四\n299 263 283\noutcall 11.00pm 到\n750+750+750+80"
    sp = -99123

    def message(self, chat, mid, text, when, *, reply=None):
        message = dict(chat=dict(id=chat,type='supergroup',title='SIANG'),message_id=mid,
                       date=int(when.timestamp()),text=text,**{'from':mirror.SOURCE})
        if reply:
            message['reply_to_message'] = reply
        self.bot.observe_work_order(message)
        return message

    def test_immediate_dispatch_blocks_before_checkin_and_keeps_actual_start(self):
        room = mirror.ROOMS['283']
        text = '283 now send rnf 12hour4s\n\n840+80=920'
        order = self.message(room, 30, text, at(24, 12))
        self.message(room, 31, '283\n12.35am\n3636 honda City grey', at(24, 30), reply=order)
        self.message(room, 32, 'in bro?', at(24, 58))
        self.message(room, 33, '没人来', at(24, 59))
        self.bot.observe_work_order(order)
        self.assertFalse(self.db.upcoming('283', at(24)))
        pending, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((pending.status, pending.base, pending.supplement), ('外出待签到', 840, 80))
        self.assertNotIn('283', [row[0] for row in self.db.overnight_codes(at(25, 2))])
        self.assertIn('待 In 确认开始时间', next(booking.overnight_report_pages(mirror.fixture.DAY, [pending])))
        self.message(room, 34, 'In3/840', at(25, 9))
        actual, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((actual.start, actual.end, actual.total, actual.status),
                         (int(at(25, 9).timestamp()), int(at(37, 9).timestamp()), 920, ''))

    def test_only_matching_room_and_valid_dispatch_can_block(self):
        room = mirror.ROOMS['283']
        for mid, text in enumerate(('283 now send rnf 12hour4s 840+80=900',
                                    '283 now send rnf 12hour4s 840+80=920?',
                                    '263 now send rnf 12hour4s 840+80=920'), 20):
            self.message(room, mid, text, at(24, 12))
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY), [])
        order = self.message(room, 30, '283 now send rnf 12hour4s 840+80=920', at(24, 12))
        self.message(room, 31, 'CC', at(24, 18), reply=order)
        self.bot.observe_work_order(order)
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY), [])

    def test_missing_duration_is_held_and_answer_updates_one_dispatch(self):
        room=mirror.ROOMS['283']
        order=self.message(room,10,'283 now send rnf 840+80=920',at(24,12))
        self.assertFalse(any(r[0]=='283' for r in self.db.overnight_codes(at(24,13))))
        self.db.reconcile_intake(at(24,13))
        self.assertEqual(self.db._db.execute("select status from booking_intake where mid=10").fetchone()[0],'waiting')
        self.message(room,11,'12h',at(24,14),reply=order)
        self.message(room,12,'12h',at(24,15),reply=order)
        actual,=self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((actual.total,actual.status),(920,'外出待签到'))

    def test_chinese_dispatch_and_relative_arrival(self):
        room=mirror.ROOMS['299']
        self.message(room,10,'299\n包夜现在送8小时\nksl hot spring\n780+120',at(25,4))
        order,=self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.codes,order.total,order.status),(('299',),900,'外出待签到'))
        self.message(mirror.ROOMS['283'],11,'283 15min 500 2hr2s\n华人生客',at(25,20))
        booked=self.db.lookup(mirror.ROOMS['283'],11)
        self.assertEqual((booked.start,booked.end),(at(25,35),at(27,35)))

    def test_unparsed_candidate_survives_and_has_one_identity(self):
        room=mirror.ROOMS['283']
        message=self.message(room,20,'283 OVN 12hour pendingdetailsxyz 840',at(21))
        self.bot.observe_work_order(message)
        missing=self.db.reconcile_intake(at(21,1))
        self.assertEqual([(r['chat'],r['mid']) for r in missing],[(room,20)])

    def test_priced_overnight_can_check_in_half_an_hour_early(self):
        room=mirror.ROOMS['283']
        self.message(room,20,'283 ovn incall 8h 800 12am',at(15,23))
        self.message(room,21,'In4,5,6 ovn800',at(23,33))
        self.db.release_no_shows(at(25))
        order,=self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.start,order.end),(int(at(23,33).timestamp()),int(at(31,33).timestamp())))

    def test_source_after_work_and_duration_as_a_reply(self):
        self.db.add_source(self.sp)
        work = self.message(mirror.ROOMS['299'],7,self.text+'\nRnF A5-2',at(14))
        source = self.message(self.sp,14,self.text.replace('到','到，地址确定了在让你知道'),at(14,3))
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY),[])
        self.assertEqual(tuple(self.db._db.execute('select sp_chat,sp_mid from joint_outcall_notes where chat=?',
                                                    (mirror.ROOMS['299'],)).fetchone()), (self.sp,14))
        self.message(self.sp,15,'OVN 8h',at(14,5),reply=source)
        for code in ('299','263','283'):
            row, = self.db.upcoming(code,at(14))
            self.assertEqual((row.start,row.end,row.amount),(at(23),at(31),'750'))
        self.message(mirror.ROOMS['283'],7,self.text+'\nRnF A5-2',at(14,6))
        self.bot.observe_work_order(work)
        order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.agent,order.total,order.supplement),('SIANG',2330,80))
        self.assertCountEqual(order.codes, ['299','263','283'])
        self.assertEqual(self.db.cancel_work_reply(mirror.ROOMS['283'],10,7).status,'partial')
        self.bot.observe_work_order(work)
        self.assertCountEqual(self.db.overnight_orders(mirror.fixture.DAY)[0].codes,['299','263'])

    def test_night_arrival_can_use_an_explicit_duration_without_guessing_from_price(self):
        self.db.add_source(self.sp)
        self.message(self.sp,20,self.text.replace('11.00pm 到','11.00pm 到 8h'),at(12))
        self.message(mirror.ROOMS['299'],18,self.text,at(14))
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY)[0].end,int(at(31).timestamp()))
        daytime = self.text.replace('11.00pm 到','12pm 到 8h')
        self.assertIsNone(booking._joint_outcall(daytime,int(at(11).timestamp())))

    def test_explicit_source_first_matching_local_and_no_duplicate(self):
        self.db.add_source(self.sp)
        self.message(self.sp,20,self.text+'\nOVN 8h',at(12))
        self.assertFalse(self.db.upcoming('299',at(12)))
        self.db.reserve(mirror.ROOMS['299'],10,'299',at(23),60,'750',work_confirmed=True)
        self.message(mirror.ROOMS['299'],10,self.text,at(14))
        self.assertEqual(len(self.db.overnight_orders(mirror.fixture.DAY)),1)
        self.assertEqual(len(self.db.upcoming('299',at(14))),1)

    def test_ambiguous_or_conflicting_sources_do_not_book(self):
        for chat in (self.sp,self.sp-1):
            self.db.add_source(chat)
            self.message(chat,20,self.text+'\nOVN 8h',at(12))
        self.message(mirror.ROOMS['299'],18,self.text,at(14))
        self.assertFalse(self.db.overnight_orders(mirror.fixture.DAY))
        self.assertFalse(self.db.upcoming('299',at(12)))

    def test_preexisting_overlap_preserves_the_other_two_schedules(self):
        self.db.add_source(self.sp)
        self.message(self.sp,20,self.text+'\nOVN 8h',at(12))
        self.db.reserve(mirror.ROOMS['283'],22,'283',at(26),60,'250',work_confirmed=True)
        self.message(mirror.ROOMS['299'],18,self.text,at(14))
        group_order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertCountEqual(group_order.codes, ['283','299','263'])
        self.assertEqual(len(self.db.upcoming('283',at(12))), 2)
        for code in ('299','263'):
            self.assertEqual(len(self.db.upcoming(code,at(12))), 1)
        assert_room_notice(self, at(14), mirror.ROOMS['283'], 60, '283')

    package = "9pm - 12hrs4s\n263 - 1050\n283 -1050\nDrivefee - 80\nTotal - 2180\nNorth Tower"

    def test_caption_and_source_create_one_overnight_for_both_workers(self):
        self.db.add_source(self.sp)
        def caption(code, mid, body, edited=False):
            msg = dict(chat=dict(id=mirror.ROOMS[code], type='supergroup'), message_id=mid,
                       date=int(at(16).timestamp()), caption=body, photo=[{}], **{'from': mirror.SOURCE})
            if edited:
                msg['edit_date'] = int(at(17).timestamp())
            self.bot.observe_work_order(msg, edited=edited)
        caption('263', 11, self.package)
        self.assertFalse(self.db.overnight_orders(mirror.fixture.DAY))
        self.message(self.sp, 14, self.package, at(16))
        caption('283', 31, self.package.replace('1050','RM1,050'), edited=True)
        caption('263', 11, self.package)
        order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.start, order.end), (int(at(21).timestamp()), int(at(33).timestamp())))
        self.assertCountEqual(order.codes, ['263','283'])
        self.assertEqual((order.service, order.base, order.supplement, order.total),
                         ('Outcall OVN 12H 4S；North Tower', 2100, 80, 2180))
        for code in order.codes:
            row, = self.db.upcoming(code, at(17))
            self.assertEqual(row.amount, '1050')
        self.assertEqual(self.db._db.execute('select count(*) from work_ovn_receipts').fetchone()[0], 2)

    def test_package_requires_matching_details(self):
        self.db.add_source(self.sp)
        self.message(self.sp, 14, self.package, at(16))
        self.message(mirror.ROOMS['263'], 11, self.package.replace('4s','3s'), at(16))
        self.assertFalse(self.db.overnight_orders(mirror.fixture.DAY))
        for original, new in [('2180','2170'), ('283 -','263 -'), ('9pm','12pm'), ('Total','Maybe total')]:
            with self.subTest(original=original):
                self.assertIsNone(booking._joint_outcall(self.package.replace(original,new),int(at(16).timestamp())))

    def test_single_overnight_arrival_and_cash_total_use_actual_checkin(self):
        self.db.add_source(self.sp)
        body = '263 OC ovn\n11点 到\nTest Hall\n750+100=850\n8H 3S'
        self.message(self.sp,11,body.replace('850\n8H 3S','850 8h3s'),at(21,54))
        room = mirror.ROOMS['263']
        self.message(room,12,body,at(21,55))
        self.message(room,13,'in5.7/850',at(23,15))
        self.message(room,13,'in5.7/850',at(23,15))
        order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.start,order.end,order.agent,order.total),
                         (int(at(23,15).timestamp()),int(at(31,15).timestamp()),'SIANG',850))
        self.assertNotIn('263',self.db.available_codes(at(25,31),60))
        self.assertNotIn('263',dict(self.db.overnight_codes(at(25,31))))
        self.assertIsNone(booking._joint_outcall(body.replace('850','950'),int(at(21).timestamp())))

    def test_itemized_long_booking_without_ovn_label(self):
        body = ("263\n9pm\n890 + 70 = 960\n12 hours\nLevel 23\nRoom vip 1\n"
                "Send up tips customer pay cash\n960 I transfer to you")
        self.message(mirror.ROOMS['263'], 31, body, at(16,56))
        self.message(mirror.ROOMS['263'], 31, body, at(16,56))
        order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertEqual((order.start, order.end, order.total),
                         (int(at(21).timestamp()), int(at(33).timestamp()), 960))
        self.assertNotIn('263', dict(self.db.overnight_codes(at(17))))
        self.assertIn('263', self.db.available_codes(at(17), 60))
        for bad in (body.replace('= 960', '= 860'), body + '\n10pm', body + '\ncancelled',
                    body.replace('9pm', '11am'), body.replace('960 I', '900 I')):
            self.assertIsNone(booking.parse_compact_overnight(bad, at(11)))
        self.message(mirror.ROOMS['283'], 32, body.replace('263', '283').replace('= 960', '= 860'), at(16,56))
        self.assertEqual(self.db._db.execute(
            "SELECT group_code FROM pending_work_order_reviews WHERE message_id=32").fetchone()[0], '283')

    def test_field_order_and_cross_room_wording_are_independent(self):
        from itertools import permutations
        sent = int(at(16).timestamp())
        want = booking._joint_outcall(self.package, sent)
        for lines in permutations(self.package.splitlines()):
            self.assertEqual(booking._joint_outcall('\n'.join(lines),sent), want, lines)
        written_per_worker = ('North Tower\n283 12h 4s RM1050\n263 12h 4s RM1050\n'
                              '车费 RM80\n9.00PM\nTotal ：RM2180')
        combined = '283 & 263\nOutcall Overnight 12hrs4s\n9pm reach North Tower\n1050+1050+80=2180'
        for body in (written_per_worker, combined, '10/2/28 星期四\n'+written_per_worker,
                     written_per_worker.partition('\nTotal')[0]):
            self.assertEqual(booking._joint_outcall(body, sent),want)
        self.db.add_source(self.sp)
        self.message(self.sp,14,combined,at(16))
        self.message(mirror.ROOMS['283'],9,written_per_worker,at(16))
        order, = self.db.overnight_orders(mirror.fixture.DAY)
        self.assertCountEqual(order.codes,['263','283'])
        self.assertEqual((order.service,order.total),('Outcall OVN 12H 4S；North Tower',2180))
        for body in [written_per_worker.replace('263 12h','263 8h'), combined+'\n10pm',
                     self.package+'\nhow much', self.package+'\nTomorrow', combined.replace('=2180','=2150')]:
            self.assertIsNone(booking._joint_outcall(body,sent))

    def test_ordinary_order_fields_in_any_order_and_photo_caption(self):
        from itertools import permutations
        for terms in permutations(['263','7pm','RM250','2h1s']):
            self.assertEqual(booking._room_booking_fields(' '.join(terms),'263'),'263 7pm 250 2h')
        self.bot.observe_work_order(dict(chat=dict(id=mirror.ROOMS['263'],type='supergroup'), message_id=80,
                                date=int(at(16).timestamp()),caption='RM250\n2h1s\n7pm\n263',photo=[{}],
                                **{'from':mirror.SOURCE}))
        row, = self.db.upcoming('263',at(16))
        self.assertEqual((row.start,row.end,row.amount),(at(19),at(21),'250'))
        for body in ('RM250 7pm 283', '263 yesterday 7pm RM250','263 RM250 7pm or 8pm',
                     '263 RM250 7pm 8h','263 7pm RM250 CC','263 7pm RM250?'):
            self.assertIsNone(booking._room_booking_fields(body,'263'))

