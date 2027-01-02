import unittest

import sp_booking_plugin as booking
import test_ovnbook as fixture
from test_work_extension import at


ROOM = -1001234567222
OTHER = -1001234567299
KOY = {'id': 2221, 'first_name': 'Koy'}
COORDINATOR = {'id': 99, 'first_name': 'Desk'}


class WorkerPackageCheckinTest(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        self.db.set_route('222', ROOM)
        self.db.set_route('299', OTHER)
        flags = dict.fromkeys(('222', '299'), ('🇹🇭', True))
        self.db.import_duty(fixture.DAY, list(flags), 100, 1, 100,
                            windows=dict.fromkeys(flags, (at(11), at(27))), overnight=flags)
        self.at = at(18)
        self.bot = booking.BookingBot(self.db, booking.Telegram('offline-test'), fixture.OWNER,
                                      'TestBot', clock=lambda: self.at)

    def post(self, text, mid, when, *, room=ROOM, sender=KOY, **fields):
        self.at = when
        title = '🇹🇭222-KOY❤️R201' if room == ROOM else '🇹🇭299-NAMI❤️R205'
        message = {'chat': {'id': room, 'type': 'supergroup', 'title': title},
                   'from': sender, 'message_id': mid, 'date': int(when.timestamp()),
                   'text': text, **fields}
        if 'edit_date' in fields:
            self.bot.on_edit(message)
        else:
            self.bot.handle(message)
        return message

    def package(self, mid=31, when=None, hours=1, **fields):
        mention = {'type': 'text_mention', 'offset': 0, 'length': 3, 'user': KOY}
        return self.post(f'Koy change {hours}H 2S (RM350)', mid, when or at(18, 22),
                         sender=COORDINATOR, entities=[mention], **fields)

    def now(self, when):
        self.post('/now', 100, when, room=fixture.DESK, sender={'id': fixture.OWNER})
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_package_waits_for_checkin_and_checkout_trims_only_the_same_visit(self):
        self.post('222 299 收250', 30, at(18, 20), sender=COORDINATOR)
        self.package()
        self.package()
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.assertEqual(self.db.upcoming('299', at(11)), [])
        self.assertEqual(self.now(at(18, 23)), 'Now\n🇹🇭 222/299')
        for _ in range(2):
            self.post('In2/350 #b', 33, at(18, 24, 27))
        row, = self.db.upcoming('222', at(11))
        self.assertEqual((row.start, row.end, row.amount), (at(18, 24), at(19, 24), '350'))
        self.assertEqual(self.now(at(19, 10)), 'Now\n🇹🇭 299\n🇹🇭 222👉7:24pm')
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        self.post('Out2', 34, at(19, 18), sender=COORDINATOR)
        self.assertEqual(self.db.get(row.id).end, at(19, 24))
        for _ in range(2):
            self.post('Out2 #b', 35, at(19, 21))
        self.assertEqual(self.db.get(row.id).end, at(19, 21))
        self.assertEqual(self.now(at(19, 22)), 'Now\n🇹🇭 222/299')
        self.assertEqual(self.db.upcoming('299', at(11)), [])

    def test_rejects_forwarded_edited_wrong_room_and_unpriced_evidence(self):
        self.package(mid=10, forward_origin={'type': 'user'})
        self.package(mid=11, edit_date=int(at(18, 23).timestamp()))
        self.package(mid=12, room=OTHER)
        self.post('222 299 收250', 13, at(18, 23), sender=COORDINATOR)
        self.post('In2/350 #b', 14, at(18, 24), room=OTHER)
        self.post('In2/350 #b', 15, at(18, 24))
        self.assertEqual(self.db.upcoming('299', at(11)), [])
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.package(mid=16, when=at(18, 25), hours=2)
        self.post('In2/250 #b', 17, at(18, 26))
        self.post('In2/350 #b', 18, at(18, 27), forward_origin={'type': 'user'})
        self.post('In2/350 #b', 19, at(18, 28), edit_date=int(at(18, 29).timestamp()))
        self.post('In2/350 #b', 20, at(18, 29), sender=COORDINATOR)
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.post('In2/350 #b', 21, at(18, 30))
        row, = self.db.upcoming('222', at(11))
        self.assertEqual((row.start, row.end), (at(18, 30), at(20, 30)))

    def test_two_possible_packages_do_not_pick_a_duration_until_disambiguated(self):
        first = self.package(mid=10, when=at(18, 20))
        self.package(mid=11, when=at(18, 21), hours=2)
        self.post('In2/350 #b', 12, at(18, 24))
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.post('cc', 13, at(18, 25), sender=COORDINATOR, reply_to_message=first)
        self.post('In2/350 #b', 14, at(18, 26))
        row, = self.db.upcoming('222', at(11))
        self.assertEqual((row.start, row.end), (at(18, 26), at(20, 26)))

    def test_matching_scheduled_appointment_keeps_its_booking_id(self):
        self.post('222 6.20pm 350', 10, at(17), sender=COORDINATOR)
        row, = self.db.upcoming('222', at(11))
        self.package(mid=11)
        self.post('In2/350 #b', 12, at(18, 24))
        confirmed, = self.db.upcoming('222', at(11))
        self.assertEqual((confirmed.id, confirmed.start, confirmed.end),
                         (row.id, at(18, 24), at(19, 24)))

    def test_unlinked_tagged_checkin_holds_time_in_its_own_room(self):
        for _ in range(2):
            self.post('In2/350 #b', 15, at(18, 24))
        case, = self.db._db.execute("SELECT * FROM work_order_reviews WHERE group_code=? AND automatic_outcome='checkin_hold' AND closed=1", ('222',)).fetchall()
        self.assertEqual(case['hold_ends'], int(at(19, 24).timestamp()))
        self.assertEqual((case['chat'], case['message_id'], case['group_code'], case['reason']),
                         (ROOM, 15, '222', 'checkin'))
        self.assertEqual(self.db.upcoming('299', at(11)), [])


if __name__ == '__main__':
    unittest.main()
