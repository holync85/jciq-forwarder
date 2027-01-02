"""Exercise room decisions through Telegram's ordered receiver, with an offline transport."""
import itertools
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sp_booking_plugin as booking
from test_source_topics import ContinueHandling, Host


def assert_room_notice(case, now, room, minutes, code):
    client = booking.Telegram("offline-test")
    boards = booking._LiveAvailabilityBoards(case.db, client, 81, "testbot")
    case.wire.reset_mock()
    boards.remind_booking_overlaps(now)
    boards.remind_booking_overlaps(now)
    notices = [call.args[1] for call in case.wire.call_args_list if call.args[0] == "sendMessage"]
    case.assertTrue(notices)
    case.assertTrue(all(msg["chat_id"] == room for msg in notices))
    case.assertEqual(sum(f"{code} overlaps by {minutes} minutes" in msg["text"] for msg in notices), 1)
    case.assertTrue(all("new" in msg["text"] and "cc" in msg["text"] for msg in notices))


class OrderedHost(Host):
    def process_new_updates(self, updates):
        for update in updates:
            for predicate, handler in self.handlers:
                if predicate(update.message) and not isinstance(handler(update.message), ContinueHandling):
                    break


class OverlapBoardsTest(unittest.TestCase):
    now = datetime(2028, 2, 10, 14, 0, tzinfo=booking.MYT)

    def setUp(self):
        # Production inventory can be supplied privately. All writes use a temporary ledger.
        self.routes = json.loads(os.environ.get("OVERLAP_TEST_ROUTES", '{"122":-3122,"MM":-3999}'))
        self.assertTrue(self.routes)
        self.desk = min(self.routes.values()) - 1
        self.sequence = itertools.count(1000)
        self.host = OrderedHost()
        self.pages = {}
        self.edited = set()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"BOOKING_DB": str(Path(tmp) / "offline.db")}))
        self.enterContext(patch.dict(sys.modules, {
            "telebot.handler_backends": SimpleNamespace(ContinueHandling=ContinueHandling)}))
        self.enterContext(patch.object(booking, "datetime", wraps=datetime)).now.return_value = self.now
        self.enterContext(patch.object(booking.Telegram, "_call", side_effect=self.telegram))
        self.db = booking.install(self.host, owner_id=81)
        self.addCleanup(self.db.close)
        for code, chat in self.routes.items():
            self.db.set_route(code, chat)
        self.db.set_duty(self.now.date(), list(self.routes))
        self.boards = booking._LiveAvailabilityBoards(self.db, booking.Telegram("offline"), 81, "testbot")

    def telegram(self, method, payload):
        chat = payload["chat_id"]
        if method == "sendMessage":
            mid = next(self.sequence)
        else:
            self.assertEqual(method, "editMessageText")
            mid = payload["message_id"]
            self.assertIn((chat, mid), self.pages)
            self.edited.add((chat, mid))
        self.pages[chat, mid] = payload["text"]
        return {"message_id": mid, "text": payload["text"]}

    def post(self, chat, text, reply=None):
        mid = next(self.sequence)
        data = {"chat": {"id": chat, "type": "supergroup"}, "message_id": mid,
                "from": {"id": 17}, "text": text, "date": int(self.now.timestamp())}
        if reply:
            data["reply_to_message"] = {"chat": data["chat"], "message_id": reply}
        update = SimpleNamespace(update_id=mid, message=SimpleNamespace(json=data))
        self.host.process_new_updates([update])
        return update

    def subscribe(self, chat, command):
        before = set(self.pages)
        self.post(chat, command)
        key, = set(self.pages) - before
        return key

    def assert_slots(self, code, now_page, list_page, end):
        self.assertIn(code + "👉" + end.replace(".", ":"), self.pages[now_page])
        self.assertIn("2.05pm-" + end + "  booking", self.pages[list_page])
        self.assertIn(end + "-3am  free", self.pages[list_page])

    def exercise_rooms(self, choice, quoted):
        now_page = self.subscribe(self.desk, "/now")
        lists = {code: self.subscribe(chat, "/list " + code) for code, chat in self.routes.items()}
        originals = {}
        new_orders = {}
        for code, chat in self.routes.items():
            originals[code] = self.post(chat, code + " 2.05pm 240").message.json["message_id"]
            new_orders[code] = self.post(chat, code + " 2.25pm 250").message.json["message_id"]
        self.boards.refresh(self.now)
        self.assertEqual(self.edited, {now_page, *lists.values()})
        for code, chat in self.routes.items():
            with self.subTest(code=code, decision=choice):
                self.assert_slots(code, now_page, lists[code], "3.25pm")
                prompt, = [mid for (dest, mid), text in self.pages.items()
                           if dest == chat and text.startswith(f"⚠️ {code} overlaps by 40 minutes")]
                before = dict(self.pages)
                now_states = booking._board_states([[now_page[1], before[now_page]]])
                self.edited.clear()
                update = self.post(chat, choice, prompt if quoted else None)
                self.host.process_new_updates([update])
                self.boards.refresh(self.now)
                expected = "3.05pm" if choice == "cc" else "3.25pm"
                self.assert_slots(code, now_page, lists[code], expected)
                self.assertEqual(self.edited, {lists[code], now_page} if choice == "cc" else set())
                updated_states = booking._board_states([[now_page[1], self.pages[now_page]]])
                for peer, page in lists.items():
                    if peer != code:
                        self.assertEqual(self.pages[page], before[page])
                        self.assertEqual(updated_states[peer], now_states[peer])
                self.assertEqual(self.db.lookup(chat, originals[code]).state, "sent")
                new = self.db.lookup(chat, new_orders[code])
                self.assertEqual(new.state, "cancelled" if choice == "cc" else "sent")
                decision, = self.db._db.execute(
                    "SELECT decision FROM overlap_notices WHERE newer=?", (new.id,)).fetchone()
                self.assertEqual(decision, choice)

    def test_new_keeps_both_slots_on_published_boards(self):
        self.exercise_rooms("new", quoted=True)

    def test_cc_updates_only_the_affected_published_boards(self):
        self.exercise_rooms("cc", quoted=False)

    def test_bare_new_keeps_both_slots(self):
        self.exercise_rooms("new", quoted=False)

    def test_quoted_cc_releases_only_the_new_slot(self):
        self.exercise_rooms("cc", quoted=True)

    def test_bare_answer_with_two_pending_new_orders_requests_the_matching_notice(self):
        code, chat = next(iter(self.routes.items()))
        for time, price in (("3pm", 240), ("3.10pm", 250), ("3.20pm", 260)):
            self.post(chat, f"{code} {time} {price}")
        self.boards.refresh(self.now)
        before = set(self.pages)
        self.post(chat, "cc")
        self.assertEqual(len(self.db.upcoming(code, self.now)), 3)
        self.assertTrue(any("Several new bookings overlap" in self.pages[key] for key in self.pages.keys()-before))
        prompt = next(mid for (dest, mid), text in self.pages.items()
                      if dest == chat and text.startswith("⚠️") and "3.20pm-4.20pm" in text)
        self.post(chat, "cc", prompt)
        self.assertEqual([r.amount for r in self.db.upcoming(code, self.now)], ["240", "250"])
        self.post(chat, "new", prompt)
        self.assertEqual([r.amount for r in self.db.upcoming(code, self.now)], ["240", "250"])

    def test_threshold_counts_only_the_intersection(self):
        code, chat = next(iter(self.routes.items()))
        for index, minutes in enumerate((15, 30, 31)):
            with self.subTest(minutes=minutes):
                hour = 15 + index * 2
                self.post(chat, f"{code} {hour}:00 240")
                self.post(chat, f"{code} {hour}:{60-minutes:02d} 250")
                before = set(self.pages)
                self.boards.remind_booking_overlaps(self.now)
                self.boards.remind_booking_overlaps(self.now)
                notices = [self.pages[key] for key in self.pages.keys()-before]
                self.assertEqual(len(notices), int(minutes > 30))
                if notices:
                    self.assertIn(f"overlaps by {minutes} minutes", notices[0])
                self.assertEqual(len(self.db.upcoming(code, self.now)), (index+1)*2)

    def test_notice_identifies_original_and_links_only_to_its_room_message(self):
        code, room = "268", -1001234567890
        self.db.set_route(code, room)
        old_mid = self.post(room, "268 10pm 300 1h").message.json["message_id"]
        new_mid = self.post(room, "268 940pm 330 1h").message.json["message_id"]
        old = self.db.lookup(room, old_mid)
        new = self.db.lookup(room, new_mid)
        self.boards.remind_booking_overlaps(self.now)
        notice, = [text for (dest, _), text in self.pages.items() if dest == room and text.startswith("⚠️")]
        self.assertIn(f"Original booking #{old.id} · 10pm-11pm · RM300", notice)
        self.assertIn(f"https://t.me/c/1234567890/{old_mid}", notice)
        self.assertIn(f"New booking #{new.id} · 9.40pm-10.40pm · RM330", notice)
        self.assertIn("Overlap: 10pm-10.40pm", notice)
