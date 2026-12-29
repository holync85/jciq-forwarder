import unittest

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
        self.assertFalse(self.db.overnight_orders(mirror.fixture.DAY))
        self.assertFalse(self.db.upcoming('299',at(12)))
        self.assertFalse(self.db.upcoming('263',at(12)))
