import unittest
from datetime import timedelta

import sp_booking_plugin as booking
import test_ovn_source_match as source
import test_work_overnight as work


INCALL = 'T71 Ovn. Incall 12h 530 10pm'
PASSIVE = -305


class OvernightLayoutTest(unittest.TestCase):
    setUp = source.SourceMatchTest.setUp
    update = source.SourceMatchTest.update
    post = source.SourceMatchTest.post
    book = source.SourceMatchTest.book
    assert_source = source.SourceMatchTest.assert_source

    def test_explicit_incall_or_outcall_and_cross_midnight_times(self):
        for text, mode, hour, duration, price in (
            (INCALL, 'Incall', 22, 12, 530),
            ('T71 overnight outcall 8hrs RM620 11pm', 'Outcall', 23, 8, 620),
            ('T71 OVN OC 8h 410 12am', 'Outcall', 0, 8, 410),
        ):
            with self.subTest(text=text):
                parsed = booking.parse_compact_overnight(text, work.NOW)
                self.assertIsNotNone(parsed)
                start = work.NOW.replace(hour=hour, minute=0) + timedelta(days=hour == 0)
                self.assertEqual((parsed.code, parsed.start, parsed.minutes, parsed.service,
                                  parsed.base, parsed.supplement),
                                 ('T71', start, duration * 60, f'{mode} OVN {duration}H', price, 0))

    def test_passive_source_report_copy_and_availability(self):
        topic = self.update('/topic', PASSIVE, 3, topic=23).message.json
        self.assertEqual(self.db.set_ovn_topic_for_group(topic), 'added')
        self.wire.reset_mock()
        self.post(INCALL, PASSIVE, 4, topic=23, title='Maple Desk')
        self.wire.assert_not_called()
        self.assertEqual(self.db.overnight_orders(source.DAY), [])

        self.post(INCALL, source.GROUP, 10)
        self.post(INCALL, source.GROUP, 10)
        self.assert_source('Maple Desk', slot='10pm–次日 10am', amount='530')
        self.assertEqual(self.db.overnight_codes(work.NOW), [('T72', '🇹🇭')])
        self.assertEqual(self.db.available_codes(work.NOW.replace(hour=20, minute=45), 60), ['T71', 'T72'])
        self.assertEqual(self.db.available_codes(work.NOW.replace(hour=20, minute=46), 60), ['T72'])
        self.assertEqual(self.db.available_codes(work.NOW.replace(hour=22, minute=0), 60), ['T72'])
        rows = self.db.overnight_orders(source.DAY)
        self.assertEqual([(r.codes, r.service, r.total) for r in rows], [(('T71',), 'Incall OVN 12H', 530)])

    def test_only_a_native_committed_order_in_the_matching_room_is_recorded(self):
        for mid, text in enumerate((
            'Quote ' + INCALL, INCALL + '?', INCALL + ' cc', 'Chg ' + INCALL,
            INCALL.replace('10pm', '13pm'), INCALL.replace('10pm', '10.67pm'),
            INCALL.replace('530', '0'), INCALL.replace('530', '-530'), INCALL.replace('530', '5,3'),
            INCALL.replace('Incall', 'maybe'), INCALL.replace('12h', '0h'),
        ), 10):
            with self.subTest(text=text):
                self.post(text, source.GROUP, mid)
                self.assertEqual(self.db.overnight_orders(source.DAY), [])
        for mid, fields in enumerate(({'quote': {'text': 'pending'}}, {'forward_origin': {'type': 'user'}},
                                      {'from': {'id': 712, 'is_bot': True}}), 40):
            self.post(INCALL, source.GROUP, mid, **fields)
        self.post(INCALL, source.ROOM2, 47)
        self.assertEqual(self.db.overnight_orders(source.DAY), [])
        self.assertIsNone(self.db.lookup(source.ROOM2, 47))

    def test_replies_keep_the_overnight_separate_from_an_ordinary_job(self):
        self.post(INCALL, source.GROUP, 10)
        self.post('T71 8pm 140', source.GROUP, 11)
        ordinary = self.update('T71 8pm 140', source.GROUP, 11).message.json
        self.post('cc', source.GROUP, 12, reply_to_message=ordinary)
        self.assert_source('未注明', slot='10pm–次日 10am', amount='530')
        original = self.update(INCALL, source.GROUP, 10).message.json
        self.post('cc', source.GROUP, 13, reply_to_message=original)
        self.post(INCALL, source.GROUP, 10)
        self.assertEqual(self.db.overnight_orders(source.DAY), [])
        self.assertIn(('T71', '🇹🇭'), self.db.overnight_codes(work.NOW))


if __name__ == '__main__':
    unittest.main()
