import unittest

import test_ovnbook as fixture
import test_shift_end as shifts


class OnlyOvernightTest(unittest.TestCase):
    setUp = shifts.TestShiftEnd.setUp
    private = shifts.TestShiftEnd.private
    at = shifts.TestShiftEnd.at
    ask = shifts.TestShiftEnd.ask
    book = shifts.TestShiftEnd.book
    roster = shifts.TestShiftEnd.roster
    post = shifts.TestShiftEnd.post
    mm_room = shifts.TestShiftEnd.mm_room

    def test_regular_availability_ends_but_overnight_eligibility_is_preserved(self):
        self.roster()
        event = self.at(15, 0, 51)
        self.post('Today I work only ovn na ka', event)
        self.post('Today I work only ovn na ka', event)
        self.post('Overnight only today', self.at(15, 40), mid=52)
        self.roster(revision=2)
        self.assertIn('MM', self.ask('/times 2pm', event))
        self.assertNotIn('MM', self.ask('/times 2.01pm', event))
        self.assertNotIn('MM', self.ask('/now', event))
        self.assertIn('908', self.ask('/now', event))
        self.assertIn('MM', self.ask('/ovn', event))
        self.assertNotIn('MM', self.ask('/now', self.at(26, 58)))
        self.roster(day_offset=1, revision=3)
        self.assertIn('MM', self.ask('/now', self.at(36)))

    def test_list_keeps_real_bookings_preparation_and_manual_pause(self):
        self.roster()
        ordinary = self.book('MM', self.at(16), 60, 15)
        self.book('MM', self.at(22), 480, 16, overnight=True)
        self.db.set_staff_pause('MM', self.at(18), self.at(19))
        self.post('今天只接过夜单', self.at(15, 0, 51))
        self.assertEqual(self.ask('/list MM', self.at(15, 0, 52)).splitlines()[1:], [
            '3pm-4pm  只接 OVN', '4pm-5pm  booking', '5pm-6pm  只接 OVN',
            '6pm-7pm  暂停接单', '7pm-9.45pm  只接 OVN',
            '9.45pm-10pm  Ovn standby', '10pm-6am  booking (OVN)',
        ])
        self.assertNotEqual(self.db.get(ordinary).state, 'cancelled')
        self.assertEqual(self.ask('/ovn', self.at(15)), 'Ovn list\n🇹🇭 908\n\nOVN Booking\nMM👉10pm')

    def test_only_native_declarations_in_a_single_bound_worker_group_apply(self):
        self.roster()
        for text in ('Only OVN?', 'Today I do not work only ovn', 'Only overnight tomorrow',
                     'INCALL OVN ONLY', 'Outcall overnight 12hrs', '今天只接过夜单吗'):
            self.post(text, self.at(15))
        self.post('OVN only', self.at(15), chat=fixture.DESK)
        self.post('OVN only', self.at(15), edited=True)
        self.post('OVN only', self.at(15), forward_origin={'type': 'user'})
        self.post('OVN only', self.at(15), **{'from': {'id': 90, 'is_bot': True}})
        self.db.set_route('A2', self.mm_room)
        self.post('OVN only', self.at(15))
        self.assertIn('MM', self.ask('/now', self.at(16)))
        self.db.unbind('A2')
        self.post('วันนี้รับเฉพาะงานค้างคืนค่ะ', self.at(24, 30))
        self.assertNotIn('MM', self.ask('/now', self.at(25)))
        self.assertIn('MM', self.ask('/ovn', self.at(25)))
        self.post('off', self.at(25, 5), mid=52)
        self.assertNotIn('MM', self.ask('/ovn', self.at(25, 10)))
