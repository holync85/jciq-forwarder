import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import sp_booking_plugin as plugin


OWNER = 100
ROSTER = -21
OTHER = -22
CLOCK = datetime(2026, 12, 26, 16, tzinfo=plugin.MYT)
STAMP = int(CLOCK.timestamp())
HOTEL = """📅 26/12/2026
🏩 GRAND JADE CIQ HOTEL
⏰ 11am - 3am
⭐ ⭐ ⭐
MM 🇲🇾 - / RM580
908 🇹🇭 - / RM210
251 🇹🇭 - OFF
====================
LATE START WORK
MM 🇲🇾 - 6pm"""


def post(mid, chat=ROSTER, sender=2, **fields):
    message = dict(chat={"id": chat, "type": "supergroup"}, message_id=mid,
                   date=STAMP+mid, **fields)
    if sender is not None:
        message["from"] = {"id": sender}
    return message


class TestRosterGroup(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_path = Path(directory.name) / "existing.db"
        # Simulate the existing group + publisher binding without calling new code.
        with sqlite3.connect(db_path) as db:
            db.execute("CREATE TABLE roster_feed (id INTEGER PRIMARY KEY CHECK(id=1),"
                       "chat INTEGER NOT NULL, sender INTEGER NOT NULL, sender_is_chat INTEGER NOT NULL)")
            db.execute("INSERT INTO roster_feed VALUES (1, ?, 9, 0)", (ROSTER,))
        self.db = plugin.Ledger(db_path)
        self.addCleanup(self.db.close)
        self.db.set_route("MM", -10)
        self.db.set_route("908", -11)
        self.db.set_route("251", -12)
        self.tg = Mock()
        self.bot = plugin.BookingBot(self.db, self.tg, OWNER, "TestBot", clock=lambda: CLOCK)

    @property
    def today(self):
        return self.db.read_duty(CLOCK.date())

    def test_legacy_binding_accepts_different_authors_but_only_in_bound_group(self):
        self.bot.handle(post(1, sender=3, text=HOTEL))
        self.assertEqual(self.today, ["908", "MM"])
        self.assertEqual(self.db.available_codes(CLOCK, 60), ["908"])
        self.assertEqual(self.db.available_codes(CLOCK.replace(hour=18), 60), ["908", "MM"])
        self.bot.handle(post(2, sender=None, sender_chat={"id": ROSTER}, caption="上班名单：MM"))
        self.assertEqual(self.today, ["MM"])
        self.bot.handle(post(3, sender=None, text="上班名单：908"))
        self.assertEqual(self.today, ["908"])
        self.bot.handle(post(4, chat=OTHER, sender=9, caption=HOTEL))
        self.assertEqual(self.today, ["908"])

    def test_other_chat_rebinding_requires_owner_reply_to_same_chat_post(self):
        self.bot.handle(post(1, text="上班名单：MM"))
        other = post(2, chat=OTHER, sender=None, caption=HOTEL)
        self.bot.handle(post(3, chat=OTHER, text="/rosterfeed", reply_to_message=other))
        self.bot.handle(post(4, sender=OWNER, text="/rosterfeed", reply_to_message=other))
        self.assertTrue(self.db.is_roster_feed(ROSTER))
        self.assertFalse(self.db.is_roster_feed(OTHER))
        self.bot.handle(post(5, chat=OTHER, sender=OWNER, text="/rosterfeed", reply_to_message=other))
        self.assertTrue(self.db.is_roster_feed(OTHER))
        self.assertFalse(self.db.is_roster_feed(ROSTER))
        self.assertEqual(self.today, ["908", "MM"])
        self.assertIn("任何人", self.tg.send.call_args.args[1])
        self.bot.handle(post(6, text="上班名单：无人上班"))
        self.assertEqual(self.today, ["908", "MM"])

    def test_chat_and_unrelated_photos_keep_valid_roster_and_its_hours(self):
        self.bot.handle(post(1, text=HOTEL))
        for mid, text in enumerate(["刚发过了", "问下上班名单：MM", "上班名单：谁现在有空？", "GRAND JADE CIQ HOTEL",
                "📅 26/12/2026\n🏩 GRAND JADE CIQ HOTEL\n⭐️⭐️⭐️⭐️⭐️",
                "📅 26/12/2026\n🏩 GRAND JADE CIQ HOTEL\n⏰ 11am - 3am\n今天的照片"], start=2):
            message = post(mid, sender=mid, photo=[{}], caption=text)
            self.bot.handle(message)
            self.bot.on_edit(dict(message, edit_date=STAMP+100))
        self.assertEqual(self.today, ["908", "MM"])
        self.assertEqual(self.db.available_codes(CLOCK, 60), ["908"])
        self.tg.send.assert_not_called()

    def test_real_invalid_roster_and_imported_message_edit_still_fail_closed(self):
        original = post(1, text=HOTEL)
        self.bot.handle(original)
        self.bot.on_edit(dict(original, text="这条名单撤回", edit_date=STAMP+20))
        self.assertIsNone(self.today)
        self.bot.on_edit(dict(original, edit_date=STAMP+21))
        self.assertEqual(self.today, ["908", "MM"])
        self.bot.handle(post(2, text=HOTEL.replace("⭐ ⭐ ⭐", "")))
        self.assertIsNone(self.today)
        self.bot.handle(post(3, text="上班名单：MM"))
        self.bot.on_edit(dict(original, text="上班名单：无人上班", edit_date=STAMP+22))
        self.assertEqual(self.today, ["MM"])
        self.bot.handle(post(4, text="上班名单：MM、错误"))
        self.assertIsNone(self.today)

    def test_rebind_during_parse_cannot_commit_old_group_post(self):
        def rebind_while_parsing(text):
            self.db.set_roster_feed(OTHER, 7, False)
            return plugin.HotelRoster(CLOCK.date(), {})
        self.bot.handle(post(1, text="上班名单：MM"))
        with patch.object(plugin, "parse_hotel", side_effect=rebind_while_parsing):
            self.bot.handle(post(2, text=HOTEL))
        self.assertEqual(self.today, ["MM"])
        self.assertTrue(self.db.is_roster_feed(OTHER))
