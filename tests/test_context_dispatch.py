import unittest

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


CARD = "🌻\n712\nTEST SPRINGS (Outcall)\n12.00am (Reach)\n8H\n3S\nRM640+RM50=RM690"


class ContextDispatchTest(unittest.TestCase):
    def setUp(self):
        fixture.MirrorWaitTest.setUp(self)
        self.room=-1712
        self.db.set_route('712', self.room)
        when=at(11)
        self.db.import_duty(fixture.fixture.DAY,['712'],int(when.timestamp()),7,int(when.timestamp()),
                            windows={'712':(when,at(27))},overnight={'712':('🇹🇭',True)})

    def post(self, mid, text, when, **kwargs):
        self.clock=when
        msg=dict(chat={'id':self.room,'type':'supergroup'}, message_id=mid,date=int(when.timestamp()),
                 text=text, **{'from':fixture.SOURCE}, **kwargs)
        self.bot.handle(msg)
        return msg

    def test_card_and_replay(self):
        self.post(20,CARD,at(18,59))
        self.post(20,CARD,at(18,59))
        order, = self.db.overnight_orders(fixture.fixture.DAY)
        self.assertEqual((order.codes,order.agent,order.base,order.supplement,order.total),(('712',),'🌻',640,50,690))
        self.assertEqual((order.start,order.end),(int(at(24).timestamp()),int(at(32).timestamp())))
        self.assertNotIn('712',[r[0] for r in self.db.overnight_starts(at(19))])

    def test_recover_original(self):
        msg=dict(chat={'id':self.room,'type':'supergroup'},message_id=22,date=int(at(18,59).timestamp()),text=CARD,**{'from':fixture.SOURCE})
        self.db.track_order_input(msg)
        self.db.restore_future_room_slots(at(19,15))
        self.assertEqual(len(self.db.overnight_orders(fixture.fixture.DAY)),1)

    def test_fragments_fill_original_even_with_replay(self):
        root=self.post(20,'给你安排一个客人',at(18))
        self.assertNotIn('712',self.db.available_codes(at(18,1),60))
        arrival=self.post(22,'15min',at(18,4),reply_to_message=root)
        self.post(23,'1shot rm270',at(18,6),reply_to_message=arrival)
        self.post(23,'1shot rm270',at(18,6),reply_to_message=arrival)
        row,=self.db.upcoming('712',at(18))
        self.assertEqual((row.source_message,row.start,row.end,row.amount),(20,at(18,19),at(19,19),'270'))

    def test_unquoted_price_and_eta_only_from_same_sender(self):
        self.post(20,'给你安排一个客人',at(18))
        self.post(21,'15min',at(18,2))
        self.post(22,'rm270',at(18,3))
        row,=self.db.upcoming('712',at(18))
        self.assertEqual((row.start,row.amount),(at(18,17),'270'))

    def test_same_room_missing_code_or_price(self):
        self.post(20,'1shot RM270 15min',at(17))
        self.post(21,'新单 9pm',at(18))
        rows=self.db.upcoming('712',at(17))
        self.assertEqual([(r.start,r.amount) for r in rows],[(at(17,15),'270'),(at(21),'')])

    def test_pending_cancel_and_ambiguous_unsolicited_fragments(self):
        a=self.post(20,'新单',at(18))
        b=self.post(21,'新单',at(18,1))
        self.post(22,'15min',at(18,2))
        self.assertFalse(self.db.upcoming('712',at(18)))
        self.post(23,'cc',at(18,3),reply_to_message=a)
        self.post(24,'15min',at(18,4),reply_to_message=b)
        self.assertEqual([r.source_message for r in self.db.upcoming('712',at(18))],[21])

    def test_partial_overnight_and_followup_total(self):
        original=self.post(20,'\n'.join(CARD.splitlines()[:-1]),at(18,59))
        row,=self.db.overnight_orders(fixture.fixture.DAY)
        self.assertIsNone(row.total)
        self.post(21,'RM640+RM50=RM690',at(19),reply_to_message=original)
        row,=self.db.overnight_orders(fixture.fixture.DAY)
        self.assertEqual(row.total,690)
        self.assertEqual(len(self.db.upcoming('712',at(19))),1)

    def test_quoted_customer_question_becomes_order_after_acceptance(self):
        original=self.post(20,'有客人，你现在能接吗？',at(18))
        self.assertFalse(self.db.untimed_room_dispatches(at(18)))
        self.bot.handle({**original,'message_id':21,'text':'可以接','from':fixture.WORKER,'reply_to_message':original})
        self.assertTrue(self.db.untimed_room_dispatches(at(18)))
        self.post(22,'15min',at(18,2),reply_to_message=original)
        row,=self.db.upcoming('712',at(18))
        self.assertEqual((row.start,row.source_message),(at(18,17),20))

    def test_room_number_is_independent_of_price(self):
        price = self.post(40, '712', at(16))
        self.post(41, '15min', at(16,1), reply_to_message=price)
        row, = self.db.upcoming('712', at(16))
        self.assertEqual((row.amount, row.source_message, row.start), ('712', 40, at(16,16)))

    def test_mirror_arrival_with_price(self):
        message = self.post(40, '客人到 mirror 240 room', at(16))
        self.bot.handle(message)
        self.assertEqual(self.db.mirror_copy(self.room,40,0)['amount'], '240')
        self.assertEqual(self.db.mirror_waiting_codes(at(16)), {'712'})
        self.post(41, 'In', at(16,2))
        row, = self.db.upcoming('712',at(16))
        self.assertEqual((row.amount, row.start), ('240', at(16,2)))

    def test_mirror_arrival_then_price(self):
        self.post(40, '客人到 mirror room', at(16))
        message = self.post(41, '240', at(16,1))
        self.bot.handle(message)
        self.post(42, 'In', at(16,2))
        row, = self.db.upcoming('712',at(16))
        self.assertEqual((row.amount, row.source_message), ('240', 40))
        self.assertFalse(self.db.untimed_room_dispatches(at(16,3)))

    def test_price_then_mirror_arrival(self):
        price = self.post(40, '240', at(16))
        self.assertTrue(self.db.untimed_room_dispatches(at(16)))
        self.post(41, '客人到 mirror room', at(16,1))
        self.bot.handle(price)
        self.assertFalse(self.db.untimed_room_dispatches(at(16,1)))
        self.assertEqual(self.db.mirror_waiting_codes(at(16,1)), {'712'})
        self.post(42, 'In', at(16,2))
        row, = self.db.upcoming('712',at(16))
        self.assertEqual(row.amount, '240')

    def test_restore_known_price_without_overwriting_confirmed_amount(self):
        self.post(40, '客人到 mirror 240 room', at(16))
        self.post(41, 'In1/270', at(16,2))
        with self.db._write() as db:
            db.execute("UPDATE mirror_offers SET amount='' WHERE chat=?", (self.room,))
            self.db._restore_mirror_prices(db)
        self.assertEqual(self.db.mirror_copy(self.room,40,0)['amount'], '240')
        row, = self.db.upcoming('712',at(16))
        self.assertEqual(row.amount,'270')

    def test_room_answer_on_same_booking_and_replayed_edit(self):
        root=self.post(40,'712 8pm 550',at(19,50))
        self.post(41,'Whose room?',at(19,57),reply_to_message=root)
        answer=self.post(42,'212',at(19,57))
        self.bot.handle(answer)
        self.bot.on_edit(dict(answer,text='0213',edit_date=int(at(19,58).timestamp())))
        order,=self.db.upcoming('712',at(19,57))
        note,=self.db._db.execute('SELECT order_mid,booking_id,room FROM room_number_answers')
        self.assertEqual(tuple(note),(40,order.id,'0213'))
        self.assertEqual(order.amount,'550')
        self.assertFalse(self.db.untimed_room_dispatches(at(19,58)))
        self.assertNotIn(42,[r['mid'] for r in self.db.reconcile_intake(at(20))])

    def test_room_answer_after_plain_question_with_unique_booking(self):
        self.post(38,'712 11pm 230',at(17))
        self.post(40,'712 8pm 550',at(19,54))
        self.post(41,'Whose room?',at(19,57))
        self.post(42,'212',at(19,57))
        self.assertEqual(tuple(self.db._db.execute('SELECT question_mid,order_mid,room FROM room_number_answers').fetchone()),(41,40,'212'))
        self.assertEqual(len(self.db.upcoming('712',at(19,57))),2)
        self.assertFalse(self.db.untimed_room_dispatches(at(19,58)))

    def test_explicit_room_answer_when_order_unknown_never_schedules(self):
        question=self.post(30,'房号多少？',at(16))
        self.post(32,'0212',at(16,15),reply_to_message=question)
        self.assertFalse(self.db.untimed_room_dispatches(at(16,15)))
        self.assertEqual(tuple(self.db._db.execute('SELECT order_mid,booking_id,room FROM room_number_answers').fetchone()),(None,None,'0212'))
        self.post(33,'270',at(16,16))
        self.assertTrue(self.db.untimed_room_dispatches(at(16,16)))
