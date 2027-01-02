import unittest
from datetime import datetime, timedelta

import sp_booking_plugin as booking
import test_work_overnight as work


class CompactOvernightTest(unittest.TestCase):
    setUp = work.TestWorkOvernight.setUp
    original = work.TestWorkOvernight.original
    report = work.TestWorkOvernight.report

    def test_dated_book_in_report_and_availability_until_cancelled(self):
        posted = work.NOW
        start = posted.replace(hour=23, minute=0)
        stamp = int(posted.timestamp())
        self.db.import_duty(posted.date(), ["T71"], stamp, 1, stamp,
                            windows={"T71": (start - timedelta(hours=12), start + timedelta(hours=4))},
                            overnight={"T71": ("🇹🇭", True)})
        order = "10/02 (Thursday)\nT71 ovn 8hrs 11pm 510"
        self.original(order)
        self.original(order)
        self.assertEqual(self.translated, [order, order])
        row, = self.report()
        self.assertEqual((row.codes, row.start, row.end, row.agent, row.total),
                         (("T71",), int(start.timestamp()), int((start+timedelta(hours=8)).timestamp()), "未注明", 510))
        self.assertEqual(self.db.overnight_codes(posted), [])
        self.assertEqual(self.db.available_codes(start, 60), [])
        self.original("cc", mid=4, reply_to_message={"message_id": 3, "chat": {"id": work.GROUP}})
        self.assertEqual(self.report(), [])
        self.assertEqual(self.db.available_codes(start, 60), ["T71"])

    def test_arrival_with_itemized_total_and_named_venue(self):
        order = "T71 12h oc 9pm到\n420+30=450\nSample KTV"
        self.original(order)
        row, = self.report()
        self.assertEqual((row.agent, row.service, row.base, row.supplement, row.total),
                         ("未注明", "Outcall OVN 12H；Sample KTV", 420, 30, 450))
        self.assertEqual(row.end - row.start, 12 * 3600)
        hotel = booking.parse_compact_overnight(order.replace("Sample KTV", "Hotel Maple"), work.NOW)
        self.assertEqual(hotel.service, "Outcall OVN 12H；Hotel Maple")

    def test_time_first_and_first_complete_edit(self):
        self.original("T71 details to follow")
        self.original("T71 11pm 8h ic ovn 510", edited=True, edit_date=int(work.NOW.timestamp())+60)
        row, = self.report()
        self.assertEqual((row.service, row.total), ("Incall OVN 8H", 510))
        self.original("T71 11pm 8h ic ovn 590", edited=True, edit_date=int(work.NOW.timestamp())+90)
        self.assertEqual(self.report()[0].total, 590)

    def test_wrong_route_ambiguity_and_source_exclusions(self):
        for order in ("T99 11pm 8h ic ovn 510", "T71 11pm 8h ic ovn 510?",
                      "Customer extend 8hrs3s 420", "T71 2h oc 9pm到\n420+30=450\nSample KTV",
                      "T71 12h oc 9pm到\n420+30=600\nSample KTV",
                      "T71 12h oc 9pm到\n420+30=450\n@sample",
                      "T71 12h oc 9pm到\n420+30=450\ncc",
                      "T71 12h oc 9pm到\n420+30=450", "T71 8h oc 11am到\n420+30=450\nSample KTV"):
            self.original(order)
        order = "T71 11pm 8h ic ovn 510"
        self.original(order, forward_origin={"type": "user"})
        self.original(order, **{"from": {"id": 9, "is_bot": True}})
        self.original(order, chat=work.SOURCE)
        self.assertEqual(self.report(), [])

    def test_explicit_business_day_and_midnight_across_year_end(self):
        posted = datetime(2028, 12, 30, 21, 15, tzinfo=booking.MYT)
        order = booking.parse_compact_overnight("31/12\nT71 12am 8h ic ovn 510", posted)
        self.assertEqual(order.start, datetime(2029, 1, 1, tzinfo=booking.MYT))
        with self.assertRaises(booking.OrderError):
            booking.parse_compact_overnight("31/02\nT71 12am 8h ic ovn 510", posted)
