import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sp_booking_plugin as booking
from test_source_topics import ContinueHandling, Host


class MidnightCatchupTest(unittest.TestCase):
    text = "920 IC Ovn\n12H 1050\n12.30AM"
    posted = datetime(2026, 12, 31, 23, 54, tzinfo=booking.MYT)

    def test_sp_and_room_share_a_single_midnight_booking(self):
        ledger = booking.Ledger(":memory:")
        self.addCleanup(ledger.close)
        ledger.set_route("920", -920)
        ledger.add_source(-42)
        bot = booking.BookingBot(ledger, booking._PreparedBookingUpdate(), 42, "testbot")
        for chat, mid in [(-42, 10), (-920, 11), (-920, 11)]:
            bot.observe_work_order({"message_id": mid, "from": {"id": 12},
                                    "chat": {"id": chat, "type": "supergroup", "title": "Night desk"},
                                    "date": int(self.posted.timestamp()), "text": self.text})
        order, = ledger.overnight_orders(self.posted.date())
        self.assertEqual((order.agent, order.service, order.total), ("Night desk", "Incall OVN 12H", 1050))
        start = datetime(2027, 1, 1, 0, 30, tzinfo=booking.MYT)
        self.assertEqual((order.start, order.end), (start.timestamp(), (start + timedelta(hours=12)).timestamp()))
        self.assertIsNone(booking.parse_compact_overnight(self.text + "\nCC", self.posted))

    def test_startup_waits_for_queued_checkin_before_first_refresh(self):
        entered, drained = threading.Event(), threading.Event()
        host = Host()
        host.process_new_updates = lambda updates: None
        original_run = booking._LiveAvailabilityBoards.run
        def run(boards, stopped, initial_sync):
            entered.set()
            original_run(boards, stopped, initial_sync)
        def poll():
            self.assertTrue(entered.wait(2))
            host.process_new_updates([SimpleNamespace(update_id=i) for i in range(100)])
            self.assertFalse(drained.is_set())
            msg = {"message_id": 3, "chat": {"id": -920, "type": "supergroup"},
                   "date": int(start.timestamp()), "from": {"id": 71}, "text": "W:2/1050"}
            host.process_new_updates([SimpleNamespace(update_id=101, message=SimpleNamespace(json=msg))])
            self.assertTrue(drained.wait(2))
        def refresh(boards, now, stopped):
            boards.db.release_no_shows(start + timedelta(minutes=20))
            drained.set()
        host.infinity_polling = poll
        start = datetime(2027, 1, 1, 0, 30, tzinfo=booking.MYT)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"BOOKING_DB": str(Path(tmp) / "test.db")}), \
                patch.dict(sys.modules, {"telebot.handler_backends": SimpleNamespace(ContinueHandling=ContinueHandling)}), \
                patch.object(booking._LiveAvailabilityBoards, "run", run), \
                patch.object(booking._LiveAvailabilityBoards, "refresh", refresh):
            db = booking.install(host, 42)
            try:
                db.set_route("920", -920)
                order = booking.parse_compact_overnight(self.text, self.posted)
                db.record_work_overnight(-920, 2, order)
                host.infinity_polling()
                self.assertEqual(db.upcoming("920", start)[0].state, "sent")
                self.assertEqual(db._db.execute("SELECT count(*) FROM ordinary_visits").fetchone()[0], 1)
            finally:
                db.close()
