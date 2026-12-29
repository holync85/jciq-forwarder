import os
import unittest
from unittest.mock import patch

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class LiveNowTest(unittest.TestCase):
    post = fixture.MirrorWaitTest.post

    def setUp(self):
        self.room = -204
        self.addCleanup(patch.stopall)
        patch.dict(fixture.ROOMS, {'275': self.room}).start()
        fixture.MirrorWaitTest.setUp(self)
        self.db.numeric_checkin_scopes = {('275', self.room, fixture.WORKER['id'])}
        self.boards = booking._LiveNowBoards(self.db, self.bot.tg, 81, 'testbot')

    def query(self, command, mid, result, topic=3, **fields):
        self.wire.return_value = {'message_id': result}
        self.host.dispatch(command, chat=-207, topic=topic, mid=mid, **fields)

    def edits(self, now):
        self.wire.reset_mock()
        self.boards.refresh(now)
        return [(payload['message_id'], payload['text']) for method, payload in
                (call.args for call in self.wire.call_args_list) if method == 'editMessageText']

    def test_latest_original_in_each_topic_updates_on_checkin_checkout_and_restart(self):
        self.query('/now', 10, 101)
        self.query('/now', 11, 102)
        self.query('/now 2h', 12, 103, topic=4)
        self.query('/times 1pm', 13, 104)
        self.post('275', 20, '1/250', at(13, 4, 37), sender=fixture.WORKER)
        self.assertTrue(self.db.availability_changed.is_set())
        changed = self.edits(at(13, 4, 40))
        self.assertEqual([mid for mid, _ in changed], [102, 103])
        for _, text in changed:
            self.assertIn('275👉2:04pm', text)
            self.assertNotIn('核对', text)
        self.assertEqual(self.edits(at(13, 5)), [])
        self.post('275', 21, 'Out 1', at(13, 20, 42), sender=fixture.WORKER)
        reopened = booking.Ledger(os.environ['BOOKING_DB'])
        self.addCleanup(reopened.close)
        self.boards = booking._LiveNowBoards(reopened, self.bot.tg, 81, 'testbot')
        for _, text in self.edits(at(13, 20, 45)):
            self.assertIn('/275/', text)
        self.assertEqual(self.wire.call_count, 2)
        self.assertTrue(self.db.open_order_reviews(fixture.fixture.DAY))

    def test_checkout_respects_next_booking_and_each_query_duration(self):
        self.query('/now', 10, 101)
        self.query('/now 2h', 12, 102, topic=4)
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        self.edits(at(13))
        self.post('275', 21, '275 2.45pm 350', at(13, 10))
        self.post('275', 22, 'Out 1', at(13, 12), sender=fixture.WORKER)
        actual = dict(self.edits(at(13, 12)))
        self.assertIn('/275/', actual[101])
        self.assertIn('275👉', actual[102])
        self.assertIn('275👉', dict(self.edits(at(13, 46)))[101])

    def test_upgrade_can_adopt_bots_own_old_board_without_new_reply(self):
        previous = {'message_id': 112, 'chat': {'id': -207, 'type': 'supergroup'},
                    'from': {'is_bot': True, 'username': 'TestBot'}, 'text': 'Now\nOld',
                    'is_topic_message': True, 'message_thread_id': 3}
        self.query('更新', 120, 999, reply_to_message=previous)
        method, payload = self.wire.call_args.args
        self.assertEqual((method, payload['message_id']), ('editMessageText', 112))
        self.assertNotEqual(payload['text'], previous['text'])

    def test_rate_limit_does_not_lose_update(self):
        self.query('/now', 10, 101)
        self.post('275', 20, '1/250', at(13), sender=fixture.WORKER)
        booking.datetime.now.return_value = at(13)
        self.wire.side_effect = booking.SendRejected('rate limited', 429, 3)
        self.assertEqual(len(self.edits(at(13))), 1)
        self.wire.side_effect = None
        self.assertEqual(self.edits(at(13, 0, 2)), [])
        self.assertEqual(len(self.edits(at(13, 0, 4))), 1)

    def test_ordered_receiver_edits_without_another_query(self):
        import threading
        from types import SimpleNamespace
        from test_source_topics import Host, ContinueHandling
        host = Host()
        published, edited, finished = threading.Event(), threading.Event(), threading.Event()
        captured = []

        def telegram(method, payload):
            if method == 'sendMessage' and payload['text'].startswith('Now'):
                published.set()
                return {'message_id': 701}
            if method == 'editMessageText':
                captured.append(payload)
                edited.set()
            return {'message_id': 702}

        def dispatch(updates):
            for update in updates:
                for predicate, handler in host.handlers:
                    if predicate(update.message) and not isinstance(handler(update.message), ContinueHandling):
                        break

        def receive(chat, mid, text):
            message = {'chat': {'id': chat, 'type': 'supergroup'}, 'message_id': mid,
                       'date': int(at(13).timestamp()), 'from': fixture.WORKER, 'text': text}
            host.process_new_updates([SimpleNamespace(update_id=mid, message=SimpleNamespace(json=message))])

        booking.datetime.now.return_value = at(13)
        host.process_new_updates = dispatch
        host.infinity_polling = lambda: finished.wait(5)
        self.wire.side_effect = telegram
        db = booking.install(host, 81)
        db.numeric_checkin_scopes = self.db.numeric_checkin_scopes
        polling = threading.Thread(target=host.infinity_polling)
        polling.start()
        try:
            receive(-207, 10, '/now')
            self.assertTrue(published.is_set())
            receive(self.room, 11, '1/250')
            self.assertTrue(edited.wait(3))
            self.assertEqual((captured[-1]['chat_id'], captured[-1]['message_id']), (-207, 701))
            self.assertIn('275👉2pm', captured[-1]['text'])
            edited.clear()
            receive(self.room, 12, 'Out 1')
            self.assertTrue(edited.wait(3))
            self.assertIn('/275/', captured[-1]['text'])
        finally:
            finished.set()
            polling.join(4)
            db.close()
