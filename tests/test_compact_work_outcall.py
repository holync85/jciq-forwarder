import unittest

import test_ovnbook as fixture
import test_worker_checkin_package as package
from test_work_extension import at


ORDER = '222 2hrs/2s \nRM 520 +80\nSample Tower Block A'
DRIVER = {'id': 84, 'first_name': 'Driver'}
CHECKIN = 'In3-4/520 #b'


class CompactWorkOutcallTest(unittest.TestCase):
    setUp = package.WorkerPackageCheckinTest.setUp
    post = package.WorkerPackageCheckinTest.post

    def order(self, mid=40):
        return self.post(ORDER, mid, at(23, 40), sender=package.COORDINATOR)

    def driver_in(self, mid, original, **fields):
        return self.post(f'{fixture.DAY:%d/%m}\n222 in\n520+80\nBank 600✅',
                         mid, at(24, 12, 41), sender=DRIVER,
                         reply_to_message=original, **fields)

    def query(self, command, when):
        self.post(command, 1000, when, room=fixture.DESK, sender={'id': fixture.OWNER})
        return self.wire.call_args.args[1]['text']

    def rows(self):
        return self.db.upcoming('222', at(23))

    def test_driver_and_worker_confirm_one_job_across_midnight(self):
        original = self.order()
        self.post('222\n11.55pm\nCar details', 42, at(23, 52), sender=DRIVER,
                  reply_to_message=original)
        self.post('Bank 600✅', 43, at(24, 10), sender=DRIVER)
        self.assertEqual(self.rows(), [])
        self.driver_in(44, original)
        interim, = self.rows()
        self.assertEqual((interim.start, interim.end), (at(24, 12), at(26, 12)))

        self.post(CHECKIN, 45, at(24, 16, 4))
        self.driver_in(44, original)
        self.post(CHECKIN, 45, at(24, 16, 4))
        self.post(CHECKIN, 46, at(24, 24))
        booked, = self.rows()
        self.assertEqual((booked.id, booked.start, booked.end, booked.amount),
                         (interim.id, at(24, 16), at(26, 16), '600'))
        self.assertNotIn('222', self.db.available_codes(at(24, 13), 1))
        self.assertFalse(self.db.overnight_orders(fixture.DAY))
        self.assertNotIn('222', self.query('/now', at(25, 20)))
        self.assertNotIn('222', self.query('/times 1.20am', at(25, 20)))
        self.assertIn('🇹🇭 222👉2:16am', self.query('/ovn', at(25, 19)))
        self.assertIn('2.16am  booking', self.query('/list 222', at(25, 20)))
        self.assertIn('🇹🇭 222👉2:16am', self.query('/now', at(26, 10)))
        self.assertIn('🇹🇭 222/299', self.query('/now', at(26, 16)))

    def test_worker_can_confirm_local_package_once_before_driver_report(self):
        original = self.order()
        self.post(CHECKIN, 45, at(24, 16, 4))
        self.driver_in(44, original)
        row, = self.rows()
        self.assertEqual((row.start, row.end), (at(24, 16), at(26, 16)))
        self.assertNotIn('222', self.db.available_codes(at(24, 13), 1))

    def test_worker_checkout_matches_job_range_and_service_amount(self):
        original = self.order()
        self.driver_in(44, original)
        self.post(CHECKIN, 45, at(24, 16))
        self.post('Out3-4/520', 46, at(25, 10), sender=DRIVER)
        self.post('Out3-4/250', 47, at(25, 15))
        row, = self.rows()
        self.assertEqual(row.end, at(26, 16))
        self.post('Out3-4/520', 48, at(25, 25))
        self.post(CHECKIN, 45, at(24, 16))
        checked_out, = self.rows()
        self.assertEqual((checked_out.id, checked_out.end), (row.id, at(25, 25)))
        self.assertIn('🇹🇭 222/299', self.query('/now', at(25, 30)))

    def test_wrong_room_wrong_amount_and_unsourced_driver_cannot_confirm(self):
        original = self.order()
        other = dict(original, chat={'id': package.OTHER, 'type': 'supergroup'})
        self.driver_in(41, other)
        self.driver_in(42, original, forward_origin={'type': 'user'})
        self.post(f'{fixture.DAY:%d/%m}\n222 in\n520+80\nBank 650✅',
                  43, at(24, 12), sender=DRIVER, reply_to_message=original)
        self.post(CHECKIN, 44, at(24, 16), room=package.OTHER)
        self.post(CHECKIN, 45, at(24, 16), forward_origin={'type': 'user'})
        self.post('In3-4/350 #b', 46, at(24, 16))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.upcoming('299', at(23)), [])

    def test_two_matching_orders_require_an_identifying_reply(self):
        self.order()
        self.order(mid=41)
        self.post(CHECKIN, 45, at(24, 16, 4))
        self.assertEqual(self.rows(), [])
        reports = self.db.open_order_reviews(fixture.DAY)
        self.assertTrue(any(r['chat'] == package.ROOM and r['message_id'] == 45 for r in reports))


if __name__ == '__main__':
    unittest.main()
