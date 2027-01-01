import unittest
from datetime import timedelta

import sp_booking_plugin as booking
import test_mirror_wait as fixture
from test_work_extension import at


class RoomShiftReports(unittest.TestCase):
    post = fixture.MirrorWaitTest.post
    setUp = fixture.MirrorWaitTest.setUp

    def test_three_originals_and_roster_views(self):
        self.post('222', 11, 'Working 3 pm ka', at(3, 52), sender=fixture.WORKER)
        self.post('263', 12, 'Tomorrow works 3 pm ka', at(1, 4), sender=fixture.WORKER)
        self.post('283', 13, 'วันนี้ฉันขอหยุดงานนะคะ', at(6, 39), sender=fixture.WORKER)
        for code in ('222', '263'):
            self.assertNotIn(code, self.db.available_codes(at(14, 59), 60))
            self.assertIn(code, self.db.available_codes(at(15), 60))
        self.assertNotIn('283', self.db.available_codes(at(23), 60))
        self.assertNotIn('283', dict(self.db.overnight_codes(at(12))))
        self.assertIn('283', self.db.available_codes(at(36), 60))
        self.assertIn('299', self.db.available_codes(at(12), 60))
        self.assertIsNone(self.db._db.execute('SELECT 1 FROM work_resume_updates WHERE day=?',
                          ((fixture.fixture.DAY-timedelta(days=1)).isoformat(),)).fetchone())

    def test_next_shift_does_not_block_current_shift(self):
        self.post('263', 12, 'Tomorrow works 3 pm ka', at(18), sender=fixture.WORKER)
        self.assertIn('263', self.db.available_codes(at(20), 60))
        self.assertNotIn('263', self.db.available_codes(at(36), 60))
        self.assertIn('263', self.db.available_codes(at(39), 60))

    def test_other_messages_do_not_change_shift(self):
        for mid, msg in enumerate(('Working 3 pm ka?', 'Customer working 3 pm ka', 'Likewise ka'), 10):
            self.post('222', mid, msg, at(4), sender=fixture.WORKER)
        self.post('283', 100, 'วันนี้ฉันขอหยุดงานนะคะ', at(7), sender={'id': 12, 'is_bot': True})
        self.assertIn('222', self.db.available_codes(at(12), 60))
        self.assertIn('283', self.db.available_codes(at(12), 60))

    def test_recovery_is_idempotent_and_room_corrections_win(self):
        entries = {'222': '3pm', '283': 'OFF'}
        self.assertEqual(self.db.restore_shift_baseline(fixture.fixture.DAY, entries), 2)
        self.post('283', 20, 'Working 5 pm ka', at(9), sender=fixture.WORKER)
        self.assertNotIn('283', self.db.available_codes(at(16), 60))
        self.assertIn('283', self.db.available_codes(at(17), 60))
        self.assertEqual(self.db.restore_shift_baseline(fixture.fixture.DAY, entries), 0)
        self.post('222', 21, 'Working 4 pm ka', at(9), sender=fixture.WORKER)
        self.assertNotIn('222', self.db.available_codes(at(15), 60))
        self.assertIn('222', self.db.available_codes(at(16), 60))
