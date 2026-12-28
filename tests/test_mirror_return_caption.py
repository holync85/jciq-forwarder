import unittest

import test_mirror_wait as mirror
from test_work_extension import at


LOCAL_BOT = {'id': 599, 'is_bot': True, 'username': 'TestBot'}
TRANSFER_TRANSLATION = '🇬🇧 English → 🇹🇭 Thai:\nGX แบงค์ เบอร์ฮาด\nไม่มีการโอน GIRO'


class MirrorReturnedCustomerPhotoTest(unittest.TestCase):
    setUp = mirror.MirrorWaitTest.setUp
    post = mirror.MirrorWaitTest.post

    def offer_and_decline(self):
        self.post('283', 6883, mirror.OFFER, at(19, 32))
        self.post('283', 6886, 'No sse customer', at(19, 36), sender=mirror.WORKER)
        self.post('283', 6889, 'Cc', at(19, 41), sender=mirror.WORKER)

    def return_and_bank(self, *, sender=mirror.WORKER):
        self.post('283', 6891, 'ลูกค้ากลับมา', at(19, 43, 12), sender=sender)
        self.post('283', 6893, 'Bank ka', at(19, 43, 24), sender=mirror.WORKER)
        bank = self.post('283', 6895, 'GX Bank Berhad', at(19, 43, 30))
        return self.post('283', 6896, TRANSFER_TRANSLATION, at(19, 43, 31),
                         sender=LOCAL_BOT, reply_to_message=bank)

    def photo(self, payment, *, caption='In2/320 #bank', sender=mirror.WORKER,
              mid=6897, room='283', **fields):
        self.clock = at(19, 45, 52)
        message = {'message_id': mid, 'date': int(self.clock.timestamp()),
                   'from': sender, 'chat': {'id': mirror.ROOMS[room], 'type': 'supergroup'},
                   'photo': [{'file_id': 'test-photo', 'width': 200, 'height': 240}],
                   'caption': caption, 'reply_to_message': payment, **fields}
        self.bot.handle(message)

    def test_mirror_starts_from_original_photo_caption_not_return_or_bank_request(self):
        self.offer_and_decline()
        payment = self.return_and_bank()
        self.assertEqual(self.db.upcoming('283', at(19)), [])
        self.wire.reset_mock()
        for _ in range(2):
            self.photo(payment)
        row, = self.db.upcoming('283', at(19))
        self.assertEqual((row.source_message, row.start, row.end, row.amount),
                         (6883, at(19, 45), at(20, 45), '320'))
        self.assertTrue(self.db.has_work_confirmation(mirror.ROOMS['283'], 6897))
        self.assertEqual(self.db.open_order_reviews(mirror.fixture.DAY), [])
        self.assertEqual(self.db.overnight_orders(mirror.fixture.DAY), [])
        self.assertFalse(any('/review' in str(call) for call in self.wire.call_args_list))
        self.post(None, 7000, '/now', at(19, 49), sender={'id': mirror.fixture.OWNER})
        self.assertIn('283👉8:45pm', self.wire.call_args.args[1]['text'])

    def test_receipt_needs_matching_author_price_and_safe_local_payment_reply(self):
        self.offer_and_decline()
        payment = self.return_and_bank()
        for mid, (target, changes) in enumerate([
                (payment, {'caption': ''}),
                (payment, {'sender': mirror.SOURCE}),
                (payment, {'caption': 'In2/250 #bank'}),
                (payment, {'quote': {'text': 'bank'}}),
                (payment, {'sender': LOCAL_BOT}),
                (payment, {'forward_origin': {'type': 'user', 'sender_user': mirror.WORKER}}),
                (payment, {'room': '299'}),
                (dict(payment, text='🇬🇧 English → 🇹🇭 Thai:\nHello'), {}),
                (dict(payment, **{'from': {'id': 808, 'is_bot': True, 'username': 'OtherBot'}}), {}),
                (dict(payment, forward_origin={'type': 'user', 'sender_user': mirror.SOURCE}), {}),
        ], start=6900):
            with self.subTest(mid=mid):
                self.photo(target, mid=mid, **changes)
                self.assertEqual(self.db.upcoming('283', at(19)), [])
                self.assertEqual(self.db.upcoming('299', at(19)), [])

    def test_someone_elses_return_cannot_authorize_a_photo_checkin(self):
        self.offer_and_decline()
        payment = self.return_and_bank(sender=mirror.SOURCE)
        self.photo(payment)
        self.assertEqual(self.db.upcoming('283', at(19)), [])

    def test_overlapping_booking_cannot_be_replaced_by_payment_reply(self):
        self.offer_and_decline()
        self.post('283', 6890, '283 7.50pm 250', at(19, 42))
        scheduled, = self.db.upcoming('283', at(19))
        payment = self.return_and_bank()
        self.photo(payment)
        self.assertEqual(self.db.upcoming('283', at(19)), [scheduled])
        self.assertIsNone(self.db.lookup(mirror.ROOMS['283'], 6883))


if __name__ == '__main__':
    unittest.main()
