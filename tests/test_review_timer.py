import sqlite3
import threading
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import sp_booking_plugin as booking
import test_ovnbook as fixture
from test_source_topics import Host


class PollingHost(Host):
    def infinity_polling(self, **kwargs):
        return self.on_poll(**kwargs)


class ReviewTimerTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.room = -1009000263
        self.db.set_route('263', self.room)
        self.db.flag_unbooked_review(self.room, 71, int(fixture.CLOCK.timestamp()), '263', 'checkin')
        self.db.close()
        self.host = PollingHost()
        self.db = booking.install(self.host, owner_id=fixture.OWNER)
        self.addCleanup(self.db.close)

    def test_persisted_case_retries_in_a_quiet_room_without_processing_another_chat(self):
        self.wire.assert_not_called()
        sent = threading.Event()
        stopped = threading.Event()
        delays = []
        calls = []

        class ClockTicks:
            set = stopped.set
            is_set = stopped.is_set

            def wait(self, delay):
                delays.append(delay)
                if len(delays) <= 3:
                    booking.datetime.now.return_value = fixture.CLOCK + timedelta(seconds=sum(delays))
                    return stopped.is_set()
                return stopped.wait()

        def send(method, payload):
            calls.append((method, payload))
            if len(calls) == 1:
                raise booking.SendRejected('retry', 429, 75)
            self.assertGreaterEqual(booking.datetime.now().timestamp(), fixture.CLOCK.timestamp() + 75)
            sent.set()
            return {'message_id': 78}

        def poll(**kwargs):
            self.assertEqual(kwargs, {'skip_pending': False})
            self.assertTrue(sent.wait(3))
            return 'done'

        self.host.on_poll = poll
        self.wire.side_effect = send
        with patch.object(booking, 'threading', SimpleNamespace(Event=ClockTicks, Thread=threading.Thread)):
            self.assertEqual(self.host.infinity_polling(skip_pending=False), 'done')
        self.assertTrue(stopped.is_set())
        self.assertEqual(delays[:3], [30, 30, 30])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][1]['chat_id'], self.room)
        self.assertEqual(calls[0][1]['reply_parameters']['message_id'], 71)
        self.assertIsNone(self.db.claim_review_alert(booking.datetime.now()))
        self.assertIsNone(self.db._stop_review_worker)

    def test_shutdown_joins_inflight_send_before_closing_ledger(self):
        sent = threading.Event()
        worker = []

        def send(*args):
            worker.append(threading.current_thread())
            sent.set()
            return {'message_id': 78}

        def stop_polling():
            self.assertTrue(sent.wait(3))
            self.db.close()
            self.assertFalse(worker[0].is_alive())
            raise KeyboardInterrupt

        self.wire.side_effect = send
        self.host.on_poll = stop_polling
        with self.assertRaises(KeyboardInterrupt):
            self.host.infinity_polling()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.db.work_codes(self.room)
        self.assertIsNone(self.db._stop_review_worker)


if __name__ == '__main__':
    unittest.main()
