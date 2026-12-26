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

    def get_me(self):
        return SimpleNamespace(username="TestBot")

    def message_handler(self, **filters):
        return lambda fn: self.handlers.append((filters["func"], fn))

    def edited_message_handler(self, **filters):
        return lambda fn: self.edits.append((filters["func"], fn))

    def dispatch(self, text, chat=-10, topic=None, owner=False, edited=False, mid=1, forum=True, **kwargs):
        body = dict(text=text, date=int(datetime.now(booking.MYT).timestamp()), message_id=mid,
                    chat={"id":chat, "type":"supergroup", "is_forum":forum}, **kwargs)
        body["from"] = {"id": 81 if owner else 9}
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
            for command in ('/now', '/agenda MM', '/duty', '/record MM 5pm 900'):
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
            self.assertFalse(host.dispatch('/now', topic=34))
            self.assertIsNotNone(db.lookup(-10, 6))
            self.assertTrue(host.dispatch('/source', owner=True))
            self.assertTrue(host.dispatch('/now', message_thread_id=19))
            self.assertFalse(host.dispatch('/now', topic=34))


if __name__ == '__main__':
    unittest.main()
