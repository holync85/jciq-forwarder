import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import sp_booking_plugin as booking


class ContinueHandling:
    pass


class Host:
    token = "offline-test"

    def __init__(self):
        self.handlers = []
        self.edits = []
        self.last_mid = {}

    def get_me(self):
        return SimpleNamespace(username="TestBot")

    def message_handler(self, **filters):
        return lambda fn: self.handlers.append((filters["func"], fn))

    def edited_message_handler(self, **filters):
        return lambda fn: self.edits.append((filters["func"], fn))

    def dispatch(self, text, chat=-10, topic=None, owner=False, edited=False, mid=None,
                 forum=True, chat_type="supergroup", **kwargs):
        if mid is None:
            mid = self.last_mid.get(chat, 0) + 1
        self.last_mid[chat] = max(mid, self.last_mid.get(chat, 0))
        body = dict(text=text, date=int(datetime.now(booking.MYT).timestamp()), message_id=mid,
                    chat={"id":chat, "type":chat_type, "is_forum":forum}, **kwargs)
        body.setdefault("from", {"id": 81 if owner else 9})
        if topic is not None:
            body.update(is_topic_message=True, message_thread_id=topic)
        msg = SimpleNamespace(json=body)
        for predicate, fn in self.edits if edited else self.handlers:
            if predicate(msg) and not isinstance(fn(msg), ContinueHandling):
                return True
        return False


class SourceTopicsTest(unittest.TestCase):
    def test_existing_whole_group_binding_survives_upgrade_until_narrowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'existing.db'
            with sqlite3.connect(path) as conn:
                conn.execute('CREATE TABLE sources (chat INTEGER PRIMARY KEY)')
                conn.execute('INSERT INTO sources VALUES (-12)')
            ledger = booking.Ledger(path)
            self.assertTrue(ledger.is_source(-12, 5))
            ledger.add_source(-12, topic=5)
            ledger.close()
            ledger = booking.Ledger(path)
            self.addCleanup(ledger.close)
            self.assertTrue(ledger.is_source(-12, 5))
            self.assertFalse(ledger.is_source(-12))
            self.assertFalse(ledger.is_source(-12, 1))
            self.assertFalse(ledger.is_source(-12, 6))
            ledger.add_source(-12, topic=6)
            ledger.set_source(-12, False, topic=5)
            self.assertFalse(ledger.is_source(-12, 5))
            self.assertTrue(ledger.is_source(-12, 6))
            self.assertTrue(ledger.has_source(-12))
            ledger.set_source(-12, False, topic=6)
            self.assertFalse(ledger.has_source(-12))

    def test_adapter_queries_reservations_edits_and_other_topics(self):
        host = Host()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'BOOKING_DB': str(Path(tmp) / 'book.db')
        }), patch.dict(sys.modules, {
            'telebot.handler_backends': SimpleNamespace(ContinueHandling=ContinueHandling)
        }), patch.object(booking, 'Telegram', autospec=True) as telegram:
            db = booking.install(host, owner_id=81)
            self.addCleanup(db.close)
            client = telegram.return_value
            client.send.return_value = 21
            self.assertFalse(host.dispatch('/source', topic=34))
            self.assertTrue(host.dispatch('/source@TestBot', topic=34, owner=True))
            self.assertEqual(client.send.call_args.kwargs['message_thread_id'], 34)
            self.assertTrue(host.dispatch('/bind MM', chat=-20, owner=True, forum=False))
            for command in ('/agenda MM', '/duty', '/record MM 5pm 900'):
                self.assertFalse(host.dispatch(command, topic=35, owner=True))
                self.assertFalse(host.dispatch(command, owner=True))
            self.assertTrue(host.dispatch('/now', topic=34))
            self.assertEqual(client.send.call_args.kwargs['message_thread_id'], 34)
            self.assertTrue(host.dispatch('/bind 999', topic=35, owner=True))
            self.assertIsNone(db.get_route('999'))
            tomorrow = datetime.now(booking.MYT).date() + timedelta(days=1)
            order = f'MM {tomorrow} 17:00 680'
            self.assertFalse(host.dispatch(order, topic=35, mid=5))
            self.assertIsNone(db.lookup(-10, 5))
            self.assertTrue(host.dispatch(order, topic=34, mid=6))
            self.assertIsNotNone(db.lookup(-10, 6))
            self.assertFalse(host.dispatch(order, topic=35, edited=True, mid=6))
            self.assertTrue(host.dispatch(order, topic=34, edited=True, mid=6))
            self.assertEqual(db.reserve(-10, 7, 'MM', datetime.now(booking.MYT), 60,
                                        '680', topic=35).status, 'not_source')
            self.assertTrue(host.dispatch('/unsource', topic=34, owner=True))
            self.assertTrue(host.dispatch('/now', topic=34))
            self.assertFalse(host.dispatch('/agenda MM', topic=34))
            self.assertIsNotNone(db.lookup(-10, 6))
            self.assertTrue(host.dispatch('/source', owner=True))
            self.assertTrue(host.dispatch('/now', message_thread_id=19))
            self.assertTrue(host.dispatch('/now', topic=34))
            self.assertFalse(host.dispatch('/agenda MM', topic=34))

    def test_now_in_unbound_groups_shares_availability_and_keeps_detailed_commands_scoped(self):
        host = Host()
        now = datetime(2026, 12, 26, 17, tzinfo=booking.MYT)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'BOOKING_DB': str(Path(tmp) / 'test.db')
        }), patch.dict(sys.modules, {
            'telebot.handler_backends': SimpleNamespace(ContinueHandling=ContinueHandling)
        }), patch.object(booking, 'Telegram', autospec=True) as telegram, patch.object(
            booking, 'datetime', wraps=datetime
        ) as clock:
            clock.now.return_value = now
            db = booking.install(host, owner_id=81)
            self.addCleanup(db.close)
            client = telegram.return_value
            client.send.return_value = 701
            db.add_source(-10, topic=3)
            db.set_route('MM', -20)
            db.set_route('908', -21)
            db.set_route('222', -22)
            db.set_duty(now.date(), ['MM', '908', '222'])
            db.reserve(-10, 66, 'MM', now, 60, '100', topic=3)
            db.reserve(-10, 67, '222', now + timedelta(minutes=90), 60, '100', topic=3)

            self.assertTrue(host.dispatch('/now', chat=-80, chat_type='group', forum=False, mid=71))
            call = client.send.call_args
            self.assertEqual(call.args, (-80, booking._stamp_board('Now\n国旗未注明 222/908\n国旗未注明 MM👉6pm', now)))
            self.assertEqual(call.kwargs, {'reply_to': 71})
            for chat, topic in [(-10, 4), (-81, 3)]:
                self.assertTrue(host.dispatch('/now@TestBot 2h', chat=chat, topic=topic, mid=72))
                self.assertEqual(client.send.call_args.args,
                                 (chat, booking._stamp_board('Now\n国旗未注明 908\n国旗未注明 MM👉6pm\n国旗未注明 222👉7:30pm', now)))
                self.assertEqual(client.send.call_args.kwargs, {'reply_to': 72, 'message_thread_id': topic})
                for txt in ['/agenda MM', '/duty', '/record MM 5pm 400', 'MM 5pm 400']:
                    self.assertFalse(host.dispatch(txt, chat=chat, topic=topic, owner=True))
                self.assertFalse(db.is_source(chat, topic))

            self.assertTrue(host.dispatch('/now', chat=-81, topic=3, sender_chat={'id': -81},
                                          **{'from': {'id': 999, 'is_bot': True}}))
            client.send.reset_mock()
            self.assertFalse(host.dispatch('/now@OtherBot', chat=-81, topic=3))
            self.assertFalse(host.dispatch('/now', chat=-81, **{'from': {'id': 99, 'is_bot': True}}))
            self.assertFalse(host.dispatch('/now', chat=-81, edited=True))
            self.assertFalse(host.dispatch('/now', chat=-81, chat_type='channel'))
            self.assertFalse(host.dispatch('/now', chat=9, chat_type='private', forum=False))
            client.send.assert_not_called()
            self.assertTrue(host.dispatch('/now', chat=81, chat_type='private', forum=False, owner=True))
            self.assertTrue(host.dispatch('/agenda MM', chat=-10, topic=3))


if __name__ == '__main__':
    unittest.main()
