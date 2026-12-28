import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_work_extension as ext


class LabeledWorkOrderNotesTest(unittest.TestCase):
    send = ext.TestWorkExtension.send

    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('950', ext.WORK)

    def test_source_and_labeled_notes_keep_original_order_and_explicit_duration(self):
        self.send('Mic\n950 11.30pm 420 2h\n客户：熟客\n备注：讲英文，现金\nPayment method: cash',
                  41, ext.at(17, 28))
        row, = self.db.upcoming('950', ext.at(18))
        self.assertEqual((row.start, row.end, row.amount, row.target_message),
                         (ext.at(23, 30), ext.at(25, 30), '420', 41))

    def test_only_recognized_note_values_are_ignored(self):
        header = '950 11.30pm 250'
        for footer in ('Remarks: prefers English and cash', '顧客備註：回頭客', 'payment: debit card',
                       '付款方式：電子錢包', 'note: regular customer', 'customer: returning'):
            with self.subTest(footer=footer):
                self.assertEqual(booking._ordinary_work_line(f'{header}\n{footer}'), header)
        for footer in ('备注：待确认', 'Remarks: cash after 2h', '備註：回頭客，取消',
                       '备注：改到十一点', 'payment: RM250', 'Customer: 950 + 222',
                       'note: cash?', '客戶：先等一下', 'Customer notes: hold', 'unrecognized footer'):
            with self.subTest(footer=footer):
                self.assertIsNone(booking._ordinary_work_line(f'{header}\n{footer}\ncash'))
        self.assertIsNone(booking._ordinary_work_line(f'備註：暫緩\n{header}\ncash'))


if __name__ == '__main__':
    unittest.main()
