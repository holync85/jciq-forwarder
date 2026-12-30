import re
import unittest
from datetime import timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture
from test_work_extension import at


OFFER = 'Mirror now 320 1hr2s\n299\n283\n263'
ROOMS = {'222': -1009000222, '263': -1009000263, '283': -1009000283, '299': -1009000299}
SOURCE = {'id': 65, 'first_name': 'Desk'}
WORKER = {'id': 99, 'first_name': 'Nami'}


class MirrorWaitTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        for code, room in ROOMS.items():
            self.db.set_route(code, room)
        flags = dict.fromkeys(ROOMS, ('🇹🇭', True))
        for offset in (0, 1):
            delta = timedelta(days=offset)
            self.db.import_duty(fixture.DAY + delta, list(ROOMS), 100 + offset, 1, 100 + offset,
                                windows=dict.fromkeys(ROOMS, (at(11) + delta, at(27) + delta)), overnight=flags)
        self.clock = at(18)
        self.bot = booking.BookingBot(self.db, booking.Telegram('offline-test'), fixture.OWNER,
                                      'TestBot', clock=lambda: self.clock)

    def post(self, code, mid, text, when, *, sender=SOURCE, **fields):
        self.clock = when
        message = {'chat': {'id': ROOMS.get(code, fixture.DESK), 'type': 'supergroup'},
                   'message_id': mid, 'date': int(when.timestamp()), 'from': sender, 'text': text, **fields}
        self.bot.handle(message)
        return message

    def lists(self, when):
        self.post(None, 1000, '/now', when, sender={'id': fixture.OWNER})
        text = self.wire.call_args.args[1]['text']
        immediate, _, waiting = text.partition('Mirror 等待')
        return set(re.findall(r'\b\d{3}\b', immediate)), set(re.findall(r'\b\d{3}\b', waiting))

    def test_local_look_with_two_prices_waits_for_visit(self):
        self.post("263", 8, "299看看260/340", at(17, 38))
        self.assertFalse(self.db.mirror_waiting_codes(at(17, 38)))
        self.post("263", 10, "263看看260/340", at(17, 39))
        self.post("263", 11, "Open door", at(17, 45))
        self.assertEqual(self.db.mirror_waiting_codes(at(17,53,59)), {"263"})
        self.assertFalse(self.db.mirror_waiting_codes(at(17,54)))
        self.assertFalse(self.db.upcoming("263", at(17)))
        self.post("263", 13, "In1/260", at(19, 5), sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(19, 6)))

    def test_only_timely_worker_acknowledgement_keeps_wait_open(self):
        room = ROOMS["263"]
        self.db.numeric_checkin_scopes.add(("263", room, WORKER["id"]))
        self.post("263", 9, "263看看260/340", at(17,39,26))
        self.post("263", 10, "ok", at(17,44))
        self.post("263", 11, "ok", at(17,54,26), sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(17,54,26)))
        self.post("263", 12, "263看看260/340", at(18))
        self.post("263", 13, "Ok ka", at(18,14,59), sender=WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(18,16)), {"263"})
        self.post("263", 14, "No see", at(18,20), sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(18,21)))

    def test_short_local_offer_question_no_and_cc_only_close_that_wait(self):
        self.db.set_route('251', -1009000251)
        self.db.set_route('280', -1009000280)
        def post(mid, text, minute, sender=SOURCE, reply=None):
            msg = dict(chat=dict(id=-1009000251, type='supergroup'), message_id=mid,
                       date=int(at(15,minute).timestamp()), text=text, **{'from': sender})
            if reply:
                msg['reply_to_message'] = reply
            self.bot.handle(msg)
            return msg
        first = post(10, '280 1s mirror R', 25)
        self.assertEqual(self.db.mirror_waiting_codes(at(15,25)), {'251'})
        post(11, 'Ok', 26, WORKER)
        post(12, 'No ka', 27, WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(15,27)), {'251'})
        post(13, 'Saw customer?', 31, reply=first)
        post(14, 'No ka', 31, WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(15,31)), set())
        other = post(15, '280 1s mirror R', 32)
        self.wire.reset_mock()
        post(16, 'Cc', 40, reply=first)
        post(16, 'Cc', 40, reply=first)
        self.wire.assert_not_called()
        self.assertEqual(self.db.mirror_waiting_codes(at(15,40)), {'251'})
        post(17, 'Cc', 41, reply=other)
        self.assertEqual(self.db.mirror_waiting_codes(at(15,41)), set())
        self.assertEqual(self.db.upcoming('280', at(11)), [])

    def test_old_unseen_short_offer_cc_preserves_other_booking_and_replay(self):
        self.post('299', 4, '299 8pm 250', at(15))
        booked, = self.db.upcoming('299', at(11))
        original = dict(chat=dict(id=ROOMS['299'], type='supergroup'), message_id=10,
                        date=int(at(15,25).timestamp()), text='280 1s mirror R', **{'from': SOURCE})
        self.wire.reset_mock()
        self.post('299', 20, 'Cc', at(15,40), reply_to_message=original)
        self.bot.handle(original)
        self.wire.assert_not_called()
        self.assertEqual(self.db.mirror_waiting_codes(at(15,41)), set())
        self.assertEqual(self.db.upcoming('299', at(11)), [booked])

    def test_five_commands_follow_the_same_mirror_lifecycle(self):
        offer = self.post('263', 10, '280 1s mirror R', at(15,25,45))
        instant = at(15,25,48)
        def answer(command, when):
            self.post(None, 1000, command, when, sender={'id': fixture.OWNER})
            return self.wire.call_args.args[1]['text']
        for cmd in ('/now', '/times 3.25pm', '/ovn'):
            text = answer(cmd, instant)
            ready, _, pending = text.partition('Mirror 等待')
            self.assertNotIn('263', ready)
            self.assertIn('263', pending)
        self.assertIn('Mirror 等待', answer('/list 263', instant))
        self.assertIn('3.40.45pm-3am  free', answer('/list 263', instant))
        self.assertFalse(self.db.overnight_orders(fixture.DAY))
        self.post('263', 11, 'Cc', at(15,25,50), reply_to_message=offer)
        for cmd in ('/now', '/times 3.25pm', '/ovn'):
            text = answer(cmd, at(15,25,55))
            self.assertNotIn('Mirror 等待', text)
            self.assertIn('263', text)
        self.assertIn('  free', answer('/list 263', at(15,25,55)))

    def test_forwarded_price_pair_cc_preserves_separate_appointment(self):
        self.db.numeric_checkin_scopes.add(("263", ROOMS["263"], WORKER["id"]))
        forward = dict(type="user", sender_user=SOURCE, date=int(at(20,37,13).timestamp()))
        offer = self.post("263", 10, "bro ctm mirror now \n250/330", at(20,37,25), forward_origin=forward)
        self.assertEqual(self.db.mirror_waiting_codes(at(20,38)), {"263"})
        self.post("263", 11, "263 930pm 250", at(20,39))
        self.post("263", 12, "ok ka", at(20,39,32), sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(20,53)))
        self.wire.reset_mock()
        self.post("263", 13, "cc", at(20,41), sender=WORKER, reply_to_message=offer)
        self.wire.assert_not_called()
        self.assertFalse(self.db.mirror_waiting_codes(at(20,41)))
        row, = self.db.upcoming("263", at(20))
        self.assertEqual((row.start,row.end,row.amount), (at(21,30),at(22,30),"250"))

    def test_time_after_shots_duration_and_price(self):
        self.post("263", 11, "263 2shot 1hour rm360 9.30pm", at(19,55))
        row, = self.db.upcoming("263", at(19))
        self.assertEqual((row.start,row.end,row.amount), (at(21,30),at(22,30),"360"))
        self.post("299", 15, "299 2 shots 2 hours rm400 10.30pm", at(20))
        row, = self.db.upcoming("299", at(20))
        self.assertEqual((row.start,row.end), (at(22,30),at(24,30)))

    def test_listed_mirror_applies_only_to_listed_room(self):
        for code in ("263","222"):
            self.post(code, 7, "251-275-263 1shot rm270 照镜now", at(14,1))
        self.assertEqual(self.db.mirror_waiting_codes(at(14,2)), {"263"})
        self.assertFalse(self.db.mirror_waiting_codes(at(14,16)))

    def test_ovn_start_respects_confirmed_overnight_buffer(self):
        self.db.reserve(fixture.DESK, 88, '263', at(23), 480, '750', overnight=True)
        def ovn(when):
            return {code for code, flag, ts in self.db.overnight_starts(when) if ts == int(when.timestamp())}
        self.assertIn('263', ovn(at(14,45)))
        self.assertNotIn('263', ovn(at(14,46)))
        self.assertIn(('buffer', int(at(22,45).timestamp()), int(at(23).timestamp())),
                      self.db.worker_schedule('263', fixture.DAY).slots)
        self.assertEqual(self.db.overnight_orders(fixture.DAY)[0].codes, ('263',))

    def test_arrival_last_and_session_checkin_use_the_original_clock(self):
        self.post('263', 12, '263 260  4.40到', at(15,32))
        row, = self.db.upcoming('263', at(11))
        self.assertEqual((row.start,row.end), (at(16,40),at(17,40)))
        self.post('263', 14, 'In3/2s/260', at(16,43))
        self.assertEqual((self.db.get(row.id).start,self.db.get(row.id).end), (at(16,43),at(17,43)))
        self.post('263', 15, 'Out3/2s/260', at(17,12))
        self.assertEqual(self.db.get(row.id).end, at(17,12))
        self.post('299', 17, '299 260  11.40到', at(11,5))
        self.assertFalse(self.db.upcoming('299', at(11)))

    def test_bare_cc_only_closes_contiguous_local_mirror(self):
        offer = self.post('299', 10, '280 1s mirror R', at(15,23))
        self.post('299', 11, 'Nami', at(15,24), entities=[{'type':'text_mention','offset':0,'length':4}])
        self.post('299', 12, 'Ok', at(15,25), sender=WORKER)
        self.post('299', 13, 'Cc', at(15,29), sender=WORKER)
        self.assertFalse(self.db.mirror_waiting_codes(at(15,29)))
        self.post('299', 20, '280 1s mirror R', at(15,30))
        self.post('299', 21, '299 5pm 250', at(15,31))
        self.post('299', 22, 'Cc', at(15,32))
        self.assertIn('299', self.db.mirror_waiting_codes(at(15,32)))
        self.assertEqual(len(self.db.upcoming('299', at(11))), 1)

    def test_local_wait_no_see_and_duplicate_forward(self):
        forward = {'type': 'user', 'sender_user': SOURCE, 'date': int(at(18).timestamp())}
        self.post('299', 10, OFFER, at(18))
        self.post('283', 20, OFFER, at(18, 1), forward_origin=forward)
        self.post('222', 30, OFFER, at(18, 2))
        self.post(None, 30, OFFER, at(18, 2))
        self.assertEqual(self.lists(at(18, 3)), ({'222', '263'}, {'283', '299'}))
        for code in ROOMS:
            self.assertEqual(self.db.upcoming(code, at(11)), [])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('283', 21, 'No sse customer', at(18, 4), sender=WORKER)
        self.post('283', 22, OFFER, at(18, 5), forward_origin=forward)
        self.post('283', 23, OFFER, at(18, 6), sender={'id': 998, 'is_bot': True})
        self.assertEqual(self.lists(at(18, 7)), ({'222', '263', '283'}, {'299'}))
        self.post('299', 11, 'No see na', at(18, 8), sender=WORKER)
        self.post('299', 10, OFFER, at(18))
        self.assertEqual(self.lists(at(18, 9)), (set(ROOMS), set()))

    def test_checkin_occupies_only_its_worker_and_checkout_releases_early(self):
        for code in ('299', '283', '263'):
            self.post(code, 10, OFFER, at(18))
        self.post('299', 11, 'In2/250', at(18, 2), sender=WORKER)
        self.post('299', 12, 'In2/320', at(18, 3), sender=WORKER,
                  forward_origin={'type': 'user', 'date': int(at(18).timestamp()), 'sender_user': SOURCE})
        self.assertEqual(self.db.upcoming('299', at(11)), [])
        self.assertEqual(self.lists(at(18, 4)), ({'222'}, {'263', '283', '299'}))
        for _ in range(2):
            self.post('299', 13, 'In2/320', at(18, 5, 29), sender=WORKER)
        row, = self.db.upcoming('299', at(11))
        self.assertEqual((row.start, row.end, row.amount), (at(18, 5), at(19, 5), '320'))
        self.assertEqual(self.lists(at(18, 6))[1], {'263', '283'})
        self.assertEqual(self.db.upcoming('283', at(11)), [])
        self.post('299', 14, 'Out2', at(18, 30), sender=WORKER)
        self.assertEqual(self.db.get(row.id).end, at(18, 30))
        self.assertEqual(self.lists(at(18, 31)), (set(ROOMS), set()))

    def test_unanswered_offer_expires_at_the_business_day_change(self):
        self.post('263', 10, OFFER, at(25, 30))
        self.assertNotIn('263', self.lists(at(26, 55))[1])
        self.post('263', 11, 'In3/320', at(27, 5), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(27)), [])
        self.assertEqual(self.lists(at(35, 5)), (set(ROOMS), set()))

    def test_bare_in_converts_one_offer_and_wait_format_matches_private_and_sp(self):
        self.post('283', 10, OFFER, at(19, 32))
        self.post(None, 20, '/now', at(19, 35), sender={'id': fixture.OWNER})
        sp = self.wire.call_args.args[1]['text']
        self.bot.handle({'chat': {'type': 'private', 'id': fixture.OWNER},
                         'from': {'id': fixture.OWNER}, 'date': int(at(19, 35).timestamp()),
                         'message_id': 21, 'text': '/now'})
        self.assertEqual(self.wire.call_args.args[1]['text'], sp)
        self.assertIn('Mirror 等待', sp)
        self.post('283', 22, 'In', at(19, 36, 39), sender=WORKER)
        row, = self.db.upcoming('283', at(19))
        self.assertEqual((row.start, row.end, row.amount), (at(19, 36), at(20, 36), '320'))
        self.assertNotIn('283', self.lists(at(19, 37))[1])

    def test_263_scheduled_slot_and_mirror_offer_remain_independent(self):
        self.db.numeric_checkin_scopes.add(('263', ROOMS['263'], WORKER['id']))
        self.post('263', 8, OFFER, at(19, 32))
        self.post('263', 9, 'Ok', at(19, 33), sender=WORKER)
        self.post('263', 11, '263 8pm 250', at(19, 37))
        scheduled, = self.db.upcoming('263', at(11))
        self.assertEqual((scheduled.start, scheduled.end, scheduled.amount),
                         (at(20), at(21), '250'))
        self.post(None, 20, '/times 8pm', at(19, 39), sender={'id': fixture.OWNER})
        self.assertIn('263👉9pm', self.wire.call_args.args[1]['text'])
        self.post('263', 12, 'In', at(19, 55), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(11)), [scheduled])
        self.post('263', 13, 'In2/250', at(19, 59), sender=WORKER)
        checked, = self.db.upcoming('263', at(11))
        self.assertEqual((checked.id, checked.amount, checked.start, checked.end),
                         (scheduled.id, '250', at(19, 59), at(20, 59)))
        self.post('263', 14, 'No see na', at(20), sender=WORKER)
        self.assertEqual(self.db.upcoming('263', at(11)), [checked])


if __name__ == '__main__':
    unittest.main()
