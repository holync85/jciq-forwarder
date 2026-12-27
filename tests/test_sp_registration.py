import os
import unittest
from unittest.mock import patch

import test_ovn_source_match as source


NEW_SP = -251
MAIN_TOPIC = 2
OTHER_TOPIC = 9
OWNER = 81
OTHER_ACCOUNT = 82
REPORT_VIEWER = 83


class RegistrationTest(unittest.TestCase):
    update = source.SourceMatchTest.update
    post = source.SourceMatchTest.post
    book = source.SourceMatchTest.book
    assert_source = source.SourceMatchTest.assert_source

    def setUp(self):
        config = patch.dict(os.environ, {'SP_BIND_USER_ID': str(OTHER_ACCOUNT),
                                         'OVNBOOK_USER_ID': str(REPORT_VIEWER)})
        config.start()
        self.addCleanup(config.stop)
        source.SourceMatchTest.setUp(self)

    def command(self, text, *, chat=NEW_SP, topic=MAIN_TOPIC, sender=OWNER, **fields):
        self.post(text, chat, self.serial + 1, topic=topic,
                  **{'from': {'id': sender}, **fields})

    def test_owner_binds_one_topic_and_following_orders_report_that_source(self):
        self.command('/sp@TestBot')
        self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.assertFalse(self.db.is_ovn_source(NEW_SP, OTHER_TOPIC))
        self.assertFalse(self.db.is_source(NEW_SP, MAIN_TOPIC))
        reply = self.wire.call_args.args[1]
        self.assertEqual((reply['chat_id'], reply['message_thread_id']), (NEW_SP, MAIN_TOPIC))
        self.wire.reset_mock()

        self.post(source.COMPACT, NEW_SP, 102, topic=OTHER_TOPIC, title='🌈🌈 F3')
        self.post(source.COMPACT, source.GROUP, 103)
        self.assert_source('未注明')
        self.wire.reset_mock()
        self.post('T71 10pm 500', NEW_SP, 104, topic=MAIN_TOPIC)
        self.post(source.COMPACT, NEW_SP, 105, topic=MAIN_TOPIC, title='🌈🌈 F3')
        self.wire.assert_not_called()
        self.assertEqual(self.db._db.execute('SELECT COUNT(*) FROM bookings').fetchone()[0], 1)
        self.assert_source('F3')

    def test_owner_can_repeat_commands_and_remove_only_the_selected_scope(self):
        self.db.add_source(NEW_SP, topic=OTHER_TOPIC)
        self.command('/sp')
        self.command('/sp')
        self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.command('/unsp', sender=REPORT_VIEWER)
        self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.command('/unsp@TestBot')
        self.command('/unsp')
        self.assertFalse(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.assertTrue(self.db.is_source(NEW_SP, OTHER_TOPIC))
        self.assertFalse(self.db.is_source(NEW_SP, MAIN_TOPIC))

    def test_other_senders_and_commands_addressed_elsewhere_do_not_bind(self):
        self.command('/sp', sender=REPORT_VIEWER)
        self.command('/sp', sender=99)
        self.command('/sp@ElsewhereBot')
        self.command('/sp', sender_chat={'id': NEW_SP})
        self.command('/sp', forward_origin={'type': 'user'})
        self.command('/sp', edited=True, edit_date=1896800000)
        self.assertFalse(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))

    def test_environment_variable_and_db_row_do_not_grant_global_rights(self):
        old_delegate = 84
        with self.db._write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS ovn_scope_operators(user_id INTEGER PRIMARY KEY)')
            db.execute('INSERT INTO ovn_scope_operators(user_id) VALUES(?)', (old_delegate,))
        for sender in (OTHER_ACCOUNT, old_delegate):
            self.command('/sp', sender=sender)
            self.assertFalse(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.command('/sp')
        for sender in (OTHER_ACCOUNT, old_delegate):
            self.command('/unsp', sender=sender)
            self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))

    def test_explicit_dispatch_binding_remains_after_owner_unbinds_passive_scope(self):
        self.db.add_source(NEW_SP, topic=MAIN_TOPIC)
        self.command('/sp')
        self.command('/unsp')
        self.assertFalse(self.db._db.execute('SELECT 1 FROM ovn_source_topics WHERE chat=? AND topic=?',
                                             (NEW_SP, MAIN_TOPIC)).fetchone())
        self.assertTrue(self.db.is_source(NEW_SP, MAIN_TOPIC))
        self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))

    def test_shared_scope_writer_only_changes_the_authorized_messages_topic(self):
        def message(chat, topic):
            update = self.update('/sp', chat, 30, topic=topic, **{'from': {'id': OTHER_ACCOUNT}})
            return update.message.json

        self.assertEqual(self.db.set_ovn_topic_for_group(message(NEW_SP, 1)), 'wrong_topic')
        self.assertEqual(self.db.set_ovn_topic_for_group(message(source.GROUP, MAIN_TOPIC)), 'reserved')
        allowed = message(NEW_SP, MAIN_TOPIC)
        self.assertEqual(self.db.set_ovn_topic_for_group(allowed), 'added')
        self.assertTrue(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))
        self.assertFalse(self.db.is_source(NEW_SP, MAIN_TOPIC))
        self.assertFalse(self.db.is_ovn_source(NEW_SP, OTHER_TOPIC))
        self.db.set_ovn_topic_for_group(allowed, enabled=False)
        self.assertFalse(self.db.is_ovn_source(NEW_SP, MAIN_TOPIC))

    def test_general_private_ordinary_groups_worker_and_roster_are_not_sp_topics(self):
        self.db.set_roster_feed(-450, 666, False)
        self.command('/sp', chat=OWNER, topic=None)
        self.command('/sp', topic=None)
        self.command('/sp', topic=1)
        self.command('/sp', chat=source.GROUP)
        self.command('/sp', chat=-450)
        ordinary = self.update('/sp', -500, 30, topic=MAIN_TOPIC, **{'from': {'id': OWNER}})
        ordinary.message.json['chat']['is_forum'] = False
        self.host.process_new_updates([ordinary])
        self.assertFalse(self.db.is_ovn_source(OWNER, MAIN_TOPIC))
        self.assertFalse(self.db.is_ovn_source(NEW_SP, 1))
        self.assertFalse(self.db.is_ovn_source(NEW_SP, None))
        self.assertFalse(self.db.is_ovn_source(source.GROUP, MAIN_TOPIC))
        self.assertFalse(self.db.is_ovn_source(-450, MAIN_TOPIC))
        self.assertFalse(self.db.is_ovn_source(-500, MAIN_TOPIC))


if __name__ == '__main__':
    unittest.main()
