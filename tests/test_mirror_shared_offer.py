import unittest

import test_mirror_return_caption as receipt
import test_mirror_wait as mirror
from test_work_extension import at


class SharedMirrorOfferTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post
    lists = mirror.MirrorWaitTest.lists
    return_and_bank = receipt.MirrorReturnedCustomerPhotoTest.return_and_bank
    photo = receipt.MirrorReturnedCustomerPhotoTest.photo

    def forward(self, code, mid, when):
        origin = {'type': 'user', 'sender_user': mirror.SOURCE, 'date': int(at(19, 31, 53).timestamp())}
        return self.post(code, mid, mirror.OFFER, when, forward_origin=origin)

    def test_return_checkin_releases_other_rooms_at_actual_checkin_second(self):
        self.post('299', 6393, mirror.OFFER, at(19, 31, 53))
        self.forward('283', 6883, at(19, 32, 1))
        self.forward('263', 6916, at(19, 32, 1))
        self.post('283', 6886, 'No sse customer', at(19, 36, 56), sender=mirror.WORKER)
        self.post('263', 6919, '263 8pm 250', at(19, 37, 7))
        ordinary, = self.db.upcoming('263', at(19))
        self.post('299', 6396, 'No see na', at(19, 37, 20), sender=mirror.WORKER)
        bank = self.return_and_bank()
        self.photo(bank)
        self.photo(bank)
        booked, = self.db.upcoming('283', at(19))
        self.assertEqual((booked.start, booked.end, booked.amount), (at(19, 45), at(20, 45), '320'))
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 35)), {'263', '283', '299'})
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 45, 51)), {'263'})
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 45, 52)), set())
        self.assertEqual(self.db.upcoming('263', at(19)), [ordinary])
        self.assertEqual(self.db.upcoming('299', at(19)), [])
        self.post(None, 1000, '/now', at(19, 49), sender={'id': mirror.fixture.OWNER})
        self.assertIn('263👉9pm', self.wire.call_args.args[1]['text'])
        for when in (at(23, 27), at(24, 35)):
            free, waiting = self.lists(when)
            self.assertIn('263', free)
            self.assertNotIn('263', waiting)

    def test_late_forward_and_repeat_checkin_cannot_take_an_already_claimed_offer(self):
        self.post('299', 10, mirror.OFFER, at(19, 31, 53))
        self.post('299', 11, 'In2/320', at(19, 34), sender=mirror.WORKER)
        self.assertEqual(len(self.db.upcoming('299', at(19))), 1)
        copy = self.forward('263', 21, at(19, 35))
        self.assertNotIn('263', self.db.mirror_waiting_codes(at(19, 36)))
        self.post('263', 22, 'In2/320', at(19, 37), sender=mirror.WORKER, reply_to_message=copy)
        self.assertEqual(self.db.upcoming('263', at(19)), [])

    def test_an_independent_offer_with_identical_terms_keeps_its_wait(self):
        self.post('299', 10, mirror.OFFER, at(19, 31, 53))
        self.forward('263', 21, at(19, 32))
        other = self.post('263', 22, mirror.OFFER, at(19, 33))
        self.post('299', 11, 'In2/320', at(19, 34), sender=mirror.WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 35)), {'263'})
        self.post('263', 23, 'No see na', at(19, 36), sender=mirror.WORKER, reply_to_message=other)
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 37)), set())

    def test_verified_forward_in_original_second_matches_and_checkout_keeps_it_released(self):
        self.post('299', 10, mirror.OFFER, at(19, 31, 53))
        self.forward('263', 20, at(19, 31, 53))
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 32)), {'263', '299'})
        self.post('299', 11, 'In2/320', at(19, 33), sender=mirror.WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 34)), set())
        self.post('299', 12, 'Out2', at(19, 45), sender=mirror.WORKER)
        self.assertEqual(self.db.mirror_waiting_codes(at(19, 46)), set())


if __name__ == '__main__':
    unittest.main()
