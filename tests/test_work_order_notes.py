import unittest

import test_ovnbook as fixture
import test_work_extension as ext


class WorkOrderNotesTest(unittest.TestCase):
    send = ext.TestWorkExtension.send
    query = ext.TestWorkExtension.query
    private = fixture.TestOvernightBook.private
    text = '950 11.30pm 250\n中国人熟客\ncash'

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('950', ext.WORK)
        self.db.import_duty(fixture.DAY, ['950'], 100, 1, 100,
                            windows={'950': (ext.at(15), ext.at(27))},
                            overnight={'950': ('🇹🇭', True)})

    def test_notes_on_original_order_update_all_availability_once(self):
        for _ in range(2):
            self.send(self.text, 10, ext.at(17, 28))
        row, = self.db.upcoming('950', ext.at(19))
        self.assertEqual((row.start, row.end, row.amount, row.target_message),
                         (ext.at(23, 30), ext.at(24, 30), '250', 10))
        self.assertEqual(self.query('/now', ext.at(19, 8)), 'Now\n🇹🇭 950')
        self.assertEqual(self.query('/times 11.30pm', ext.at(19, 8)),
                         'Times 11.30pm\n🇹🇭 950👉12:30am')
        self.assertEqual(self.query('/ovn', ext.at(19, 8)), 'Ovn list\n🇹🇭 950👉12:30am')
        self.assertTrue(self.private(fixture.VIEWER, '/ovnbook'))
        self.assertIn('0 单', self.wire.call_args.args[1]['text'])

    def test_backfill_uses_the_original_message_and_reply_cancels_just_once(self):
        original = {'chat': {'id': ext.WORK}, 'date': int(ext.at(17, 28).timestamp()),
                    'message_id': 11, 'from': {'id': 9}, 'text': self.text}
        for mid in (12, 13):
            self.send('/record', mid, ext.at(19), owner=True, reply_to_message=original)
        row, = self.db.upcoming('950', ext.at(19))
        self.assertEqual((row.target_message, row.start), (11, ext.at(23, 30)))
        self.send('cc', 14, ext.at(19, 5), reply_to_message=original)
        self.send(self.text, 11, ext.at(17, 28))
        self.assertEqual(self.db.get(row.id).state, 'cancelled')
        self.assertEqual(self.query('/times 11.30pm', ext.at(19, 8)), 'Times 11.30pm\n🇹🇭 950')

    def test_explicit_duration_applies_and_operational_lines_are_not_notes(self):
        for mid, extra in enumerate(('950 11pm 320', 'cc', '改 10pm', '/now', '2h', 'cash?'), 20):
            with self.subTest(extra=extra):
                self.send(f'950 8pm 250\n现金\n{extra}', mid, ext.at(17, 28))
                self.assertIsNone(self.db.lookup(ext.WORK, mid))
        self.send('950 8pm 420 2h\ncash', 30, ext.at(17, 28))
        row, = self.db.upcoming('950', ext.at(18))
        self.assertEqual((row.start, row.end), (ext.at(20), ext.at(22)))


if __name__ == '__main__':
    unittest.main()
