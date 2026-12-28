import unittest

import test_ovnbook as fixture
import test_work_extension as ext


class RoomVisitTest(unittest.TestCase):
    setUp = ext.TestWorkExtension.setUp
    send = ext.TestWorkExtension.send
    query = ext.TestWorkExtension.query

    def visit(self, text, mid, hour, minute, **fields):
        self.send(text, mid, ext.at(hour, minute, 42), **fields)

    def test_room_request_begins_on_in_and_early_checkout_releases_only_that_visit(self):
        self.visit('222 房号 190', 10, 12, 40)
        self.assertEqual(self.db.upcoming('222', ext.at(11)), [])
        self.visit('In 2 190', 11, 13, 6)
        self.visit('In 2 190', 11, 13, 6)
        row, = self.db.upcoming('222', ext.at(11))
        self.assertEqual((row.start, row.end), (ext.at(13, 6), ext.at(14, 6)))
        self.assertIn('222👉2:06pm', self.query('/now', ext.at(13, 10)))
        self.visit('Out 2', 12, 13, 32, **{'from': {'id': 415}})
        self.visit('Out 1', 13, 13, 33)
        self.assertEqual(self.db.get(row.id).end, ext.at(14, 6))
        self.visit('Out 2', 14, 13, 38)
        self.visit('Out 2', 15, 13, 48)
        self.assertEqual(self.db.get(row.id).end, ext.at(13, 38))
        self.assertIn('222', self.db.available_codes(ext.at(13, 38), 60))
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])

    def test_checkout_for_a_numbered_scheduled_visit_preserves_its_identity_and_duration(self):
        self.visit('222 12pm 360 2h', 31, 11, 0)
        scheduled, = self.db.upcoming('222', ext.at(11))
        self.visit('in1.2/360', 32, 11, 57)
        self.assertEqual(self.db.get(scheduled.id).end, ext.at(13, 57))
        self.visit('out1.2/360', 33, 13, 21)
        self.assertEqual(self.db.get(scheduled.id).end, ext.at(13, 21))

    def test_unbound_misaddressed_ambiguous_and_cancelled_requests_do_not_book(self):
        self.visit('111 房号 190', 20, 12, 20)
        self.visit('In 1 190', 21, 12, 22)
        self.visit('222 房号 190', 22, 12, 30)
        self.visit('cc', 23, 12, 32, reply_to_message={'message_id': 22, 'chat': {'id': ext.WORK}})
        self.visit('In 2 190', 24, 12, 34)
        self.visit('222 房号 190', 25, 12, 45)
        self.visit('222 房号 190', 26, 12, 46)
        self.visit('In 3 190', 27, 12, 48)
        self.assertEqual(self.db.upcoming('222', ext.at(11)), [])
