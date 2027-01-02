import unittest
from itertools import permutations
from datetime import datetime, timedelta

import sp_booking_plugin as booking
import test_work_time_last as work


class RelativeArrivalTest(unittest.TestCase):
    setUp = work.TimeLastWorkOrderTest.setUp
    post = work.TimeLastWorkOrderTest.post
    order = "268 2s 1h rm370 20min"
    sent = datetime(2027, 1, 1, 22, 43, 28, tzinfo=booking.MYT)
    room = -268

    def prepare_room(self):
        self.db.set_route("268", self.room)
        stamp = int(self.sent.timestamp())
        self.db.import_duty(self.sent.date(), ["268"], stamp, 2, stamp)

    def check_slot(self):
        start = self.sent.replace(second=0) + timedelta(minutes=20)
        row, = self.db.upcoming("268", self.sent)
        self.assertEqual((row.start, row.end, row.amount), (start, start + timedelta(hours=1), "370"))
        self.assertNotIn("268", self.db.available_codes(self.sent, 60))

    def test_native_booking_and_replay(self):
        self.prepare_room()
        for _ in range(2):
            self.post(self.order, 42, when=self.sent, chat=self.room)
        self.check_slot()

    def test_startup_recovery_uses_original_time(self):
        self.prepare_room()
        self.db.track_order_input({"chat": {"id": self.room, "type": "supergroup"},
                                   "message_id": 42, "date": int(self.sent.timestamp()),
                                   "from": {"id": 9}, "text": self.order})
        self.db.restore_future_room_slots(self.sent + timedelta(minutes=21))
        self.db.restore_future_room_slots(self.sent + timedelta(minutes=22))
        self.check_slot()

    def test_short_eta_recovery_uses_original_time_and_obeys_later_cancellation(self):
        self.prepare_room()
        stamp = int(self.sent.timestamp())
        original = {"chat": {"id": self.room, "type": "supergroup"}, "message_id": 42,
                    "date": stamp, "from": {"id": 9}, "text": "268 15min 250\n华人生客\ncash"}
        self.db.track_order_input(original)
        self.db.restore_future_room_slots(self.sent + timedelta(minutes=16))
        self.db.restore_future_room_slots(self.sent + timedelta(minutes=17))
        row, = self.db.upcoming("268", self.sent)
        start = self.sent.replace(second=0) + timedelta(minutes=15)
        self.assertEqual((row.start, row.end, row.amount), (start, start + timedelta(hours=1), "250"))

        self.db.track_order_input(dict(original, message_id=50))
        self.db.track_order_input(dict(original, message_id=51, text="CC"))
        self.db.restore_future_room_slots(self.sent)
        self.assertIsNone(self.db.lookup(self.room, 50))

    def test_eta_fields_in_any_order_and_ambiguous_fields(self):
        posted = int(self.sent.timestamp())
        for parts in permutations(('251', '1shot', 'rm270', '15min', '2h')):
            text = ' '.join(parts) + ' cash'
            with self.subTest(text=text):
                order = booking.parse_order(booking._ordinary_work_line(text, posted=posted), self.sent)
                self.assertEqual((order.code, order.amount, order.minutes), ('251', '270', 120))
                self.assertEqual(order.start, self.sent.replace(second=0) + timedelta(minutes=15))
        for tail in ('1shot 15min', '2shot rm270', '15min rm270 rm280', '15min rm270 25min',
                     '1shot rm270 15min?', '1shot rm270 15min cc', '15min rm270/350',
                     '15min rm270 2h 3h', '15min 2700abc'):
            self.assertIsNone(booking._relative_room_line(['251 ' + tail], posted), tail)

    def test_native_short_shot_booking_preserves_later_booking_on_replay(self):
        self.db.set_route("251", -251)
        stamp = int(self.sent.timestamp())
        self.db.import_duty(self.sent.date(), ["251"], stamp, 2, stamp)
        self.post("251 1am 250", 40, when=self.sent, chat=-251)
        for _ in range(2):
            self.post("251 1shot rm270 15min", 42, when=self.sent, chat=-251)
        first, second = self.db.upcoming("251", self.sent)
        start = self.sent.replace(second=0) + timedelta(minutes=15)
        self.assertEqual((first.start, first.end, first.amount), (start, start + timedelta(hours=1), "270"))
        self.assertEqual((second.start.hour, second.amount), (1, "250"))
