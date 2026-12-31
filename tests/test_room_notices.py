import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_work_extension as rooms


class RoomNotices(unittest.TestCase):
    setUp = rooms.TestWorkExtension.setUp
    send = rooms.TestWorkExtension.send
    query = rooms.TestWorkExtension.query

    def test_food_errands_wait_for_each_author(self):
        for chat, code, mid, text in [
            (rooms.WORK, "222", 10, "i go buy food,come back i tell you ka"),
            (rooms.OTHER_WORK, "908", 15, "I go buy food na ka,come back I tell you ka"),
        ]:
            self.send(text, mid, rooms.at(12, mid), chat=chat)
            self.assertTrue(self.db.pending_delay(code, int(rooms.at(12, 30).timestamp())))
            self.assertNotIn(code, self.db.available_codes(rooms.at(12, 30), 60))
        self.send("come back already ka", 17, rooms.at(12, 45))
        self.assertEqual(self.db.available_codes(rooms.at(12, 45), 60), ["222"])

    def test_room_package_blocks_only_the_reserved_interval(self):
        text = ("10pm 222\n12hrs/4s\nRM 1000 +100\nSample Residence BLK\n"
                "BLK 顾客等下再 update\n\ncus :甲乙\n\n甲乙 @sample")
        self.send(text, 15, rooms.at(12, 13))
        self.send(text, 15, rooms.at(12, 13))
        rows = self.db.overnight_orders(fixture.DAY)
        self.assertEqual(len(rows), 1)
        order, = rows
        self.assertEqual((order.start, order.end), tuple(int(rooms.at(h).timestamp()) for h in (22, 34)))
        self.assertEqual((order.base, order.supplement, order.total), (1000, 100, 1100))
        self.assertIn("12H4S", order.service)
        self.assertIn("Sample Residence", order.service)
        self.assertIn("222", self.db.available_codes(rooms.at(12, 13), 60))
        self.assertNotIn("222", self.db.available_codes(rooms.at(22), 60))
        for bad in (text + "\n取消", text.replace("RM 1000 +100", "RM ?"), text + "\n6pm 908"):
            self.assertIsNone(booking.parse_compact_overnight(bad, rooms.at(12, 13)))
