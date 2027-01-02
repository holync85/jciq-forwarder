import unittest
from datetime import datetime, timedelta

import sp_booking_plugin as booking
import test_ovnbook as fixture
import test_source_topics as source


WORK = -201
OTHER_WORK = -202


def at(hour, minute=0, second=0):
    return datetime.combine(fixture.DAY, datetime.min.time(), booking.MYT) + timedelta(
        hours=hour, minutes=minute, seconds=second)


class TestWorkExtension(unittest.TestCase):
    def setUp(self):
        fixture.TestOvernightBook.setUp(self)
        flags = {'222': ('🇹🇭', True), '908': ('🇹🇭', True)}
        self.db.set_route('222', WORK)
        self.db.set_route('908', OTHER_WORK)
        self.db.import_duty(fixture.DAY, list(flags), 100, 1, 100,
                            windows=dict.fromkeys(flags, (at(11), at(27))), overnight=flags)

    def send(self, text, mid, when, chat=WORK, **fields):
        source.datetime.now.return_value = when
        booking.datetime.now.return_value = when
        return self.host.dispatch(text, chat=chat, mid=mid, **fields)

    def query(self, command, when):
        self.query_mid = getattr(self, 'query_mid', 100) + 1
        self.assertTrue(self.send(command, self.query_mid, when, chat=fixture.DESK))
        return booking._BOARD_FOOTER.sub('', self.wire.call_args.args[1]['text'])

    def test_contextual_clock_and_mixed_conversation_confirmation(self):
        staff = {"from":{"id":10,"language_code":"th"}}
        self.db.numeric_checkin_scopes.add(("222",WORK,10))
        self.send("start work time?",20,at(9,40))
        self.send("2pm",21,at(9,44),**staff)
        self.assertIn("222👉2pm",self.query("/now",at(10)))
        self.send("start work time?",25,at(10,5))
        self.send("222 5pm 250",26,at(10,6))
        self.send("3",27,at(10,7),**staff)
        self.assertIn("222👉2pm",self.query("/now",at(10,8)))
        boards = booking._LiveAvailabilityBoards(self.db,booking.Telegram("test"),fixture.OWNER,"test")
        self.wire.return_value={"message_id":30}
        boards.ask_pending_delays(at(10,8))
        self.assertIn("3pm",self.wire.call_args.args[1]["text"])
        self.assertIn("Do you start work at 3pm?",self.wire.call_args.args[1]["text"])
        self.wire.reset_mock()
        boards.ask_pending_delays(at(10,9))
        self.wire.assert_not_called()
        reply = {"chat":{"id":WORK},"message_id":30}
        self.send("yes",31,at(10,10),reply_to_message=reply,**{"from":{"id":11}})
        self.assertIn("222👉2pm",self.query("/now",at(10,10)))
        self.send("ใช่ค่ะ",32,at(10,11),reply_to_message=reply,**staff)
        self.assertIn("222👉3pm",self.query("/now",at(10,12)))
        self.send("start work time?",35,at(10,13))
        self.send("3",36,at(10,14),**staff)
        self.assertEqual(self.db._db.execute("select max(message_id) from work_resume_updates").fetchone()[0],36)
        self.send("start work time?",37,at(10,15))
        self.send("3",38,at(10,16),**{"from":{"id":11}})
        self.assertIsNotNone(self.db._db.execute("select 1 from shift_clarifications where mid=38 and done=0").fetchone())

    def test_translation_retry_preserves_source_and_checks_the_clock(self):
        self.send("Je commence le travail à 14:30",10,at(9,40))
        self.db.process_shift_translations(at(9,41),lambda raw:None)
        self.assertFalse(self.db._db.execute("select 1 from work_resume_updates").fetchone())
        self.db.process_shift_translations(at(9,43),lambda raw:"I start work at 2.30pm.")
        self.assertIn("222👉2:30pm",self.query("/now",at(10)))
        self.assertEqual(self.db._db.execute("select message_id from work_resume_updates").fetchone()[0],10)
        self.send("Je commence le travail à 16:00",11,at(10,2))
        self.db.process_shift_translations(at(10,3),lambda raw:"I start work at 5pm.")
        self.assertIn("222👉2:30pm",self.query("/now",at(10,4)))
        self.assertIsNotNone(self.db._db.execute("select 1 from shift_clarifications where mid=11 and done=0").fetchone())
        self.send("我晚一点到",12,at(10,5))
        self.assertTrue(self.db.pending_delay("222",int(at(10,6).timestamp())))
        self.send("我回来了",13,at(10,8))
        self.assertFalse(self.db.pending_delay("222",int(at(10,9).timestamp())))

    def test_ambiguous_personal_phrase_and_targeted_shift_question(self):
        self.send("我两点才来",20,at(9,15))
        row = self.db._db.execute("select question from shift_clarifications where mid=20").fetchone()
        self.assertIn("2pm",row[0])
        self.assertFalse(self.db._db.execute("select 1 from work_resume_updates").fetchone())
        target = {"type":"text_mention","offset":0,"length":3,"user":{"id":12}}
        self.send("May start work time?",25,at(9,20),entities=[target])
        self.send("4pm",26,at(9,21),**{"from":{"id":12}})
        self.assertIn("222👉4pm",self.query("/now",at(10)))
        self.send("222 6pm 250",27,at(10))
        self.send("5pm",28,at(10,2),reply_to_message={"chat":{"id":WORK},"message_id":27,"text":"222 6pm 250"},**{"from":{"id":12}})
        self.assertIn("222👉4pm",self.query("/now",at(10,3)))

    def test_confirmed_personal_phrase_and_stale_question(self):
        worker = {"from":{"id":10,"language_code":"en"}}
        self.send("start work time?",20,at(9,10))
        self.send("blue 2pm",21,at(9,11),**worker)
        boards = booking._LiveAvailabilityBoards(self.db,booking.Telegram("test"),fixture.OWNER,"test")
        self.wire.return_value = {"message_id":22}
        boards.ask_pending_delays(at(9,12))
        self.send("yes",23,at(9,13),**worker)
        self.assertIn("222👉2pm",self.query("/now",at(9,14)))
        self.send("blue 4pm",24,at(9,15),**worker)
        self.assertIn("222👉4pm",self.query("/now",at(9,16)))
        self.send("blue 5pm",25,at(9,17),**{"from":{"id":11}})
        self.assertIn("222👉4pm",self.query("/now",at(9,18)))
        self.send("start work time?",26,at(9,19))
        self.send("blue 1",27,at(9,20),**worker)
        self.wire.return_value = {"message_id":28}
        boards.ask_pending_delays(at(9,21))
        self.send("no",29,at(9,22),**worker)
        self.wire.return_value = {"message_id":30}
        boards.ask_pending_delays(at(9,23))
        self.assertIn("What time",self.wire.call_args.args[1]["text"])
        self.send("I start work at 6pm",31,at(9,24),**worker)
        self.send("yes",32,at(9,25),reply_to_message={"chat":{"id":WORK},"message_id":30},**worker)
        self.assertIn("222👉6pm",self.query("/now",at(9,26)))

    def test_edit_discards_pending_language_job(self):
        self.send("Je commence le travail à 14:30",10,at(9,40))
        self.send("booking 3pm",10,at(9,40),edited=True,edit_date=int(at(9,41).timestamp()))
        self.db.process_shift_translations(at(9,42),lambda raw:self.fail("superseded text translated"))
        self.assertFalse(self.db._db.execute("select 1 from work_resume_updates").fetchone())

    def test_punctuated_room_start_wakes_live_boards(self):
        self.db.import_duty(fixture.DAY, None, 101, 2, 101)
        self.db.availability_changed.clear()
        self.send("เริ่มงาน. 11.00", 10, at(10,31,37))
        self.assertTrue(self.db.availability_changed.is_set())
        for command in ("/now", "/ovn", "/list 222"):
            self.assertIn("222👉11am", self.query(command, at(10,32)))
        posted = int(at(10,31,37).timestamp())
        for raw in ("เริ่มงาน:11:00", "Start work: 11.00", "开工：11am"):
            self.assertEqual(booking.parse_work_resume(raw, posted), (int(at(11).timestamp()), False))
        for raw in ("เริ่มงาน. 11.00?", "客户开工：11am", "เริ่มงาน. 11.90"):
            self.assertIsNone(booking.parse_work_resume(raw, posted))

    def test_early_room_report_visible_until_working_list_arrives(self):
        self.db.import_duty(fixture.DAY, None, 101, 2, 101)
        self.send("เริ่มงาน2pm", 10, at(9,44))
        for command in ("/now", "/times 2pm", "/list 222", "/ovn"):
            reply = self.query(command, at(10,10))
            self.assertIn("222👉2pm", reply)
            self.assertNotIn("908", reply)
        self.assertIsNone(self.db.read_duty(fixture.DAY))
        self.send("เริ่มงาน3pm", 11, at(10,15))
        self.assertIn("222👉3pm", self.query("/now", at(10,16)))
        self.assertNotIn("222👉2pm", self.query("/now", at(10,16)))
        self.db.import_duty(fixture.DAY, ["222"], 102, 3, 102,
                            windows={"222":(at(11),at(27))}, overnight={"222":("🇹🇭",False)})
        self.assertIn("222👉3pm", self.query("/now", at(11)))
        self.assertNotIn("222", self.query("/ovn", at(11)))

    def test_numbered_room_meal_breaks_release_on_time_without_creating_a_booking(self):
        self.send("Now I go eat rnf na ka 1 hour", 10, at(17, 41, 26))
        self.send("ไปกินข้าว 1ชั่วโมง", 20, at(18, 18, 42), chat=OTHER_WORK)
        for command in ("/now", "/times 6.30pm", "/ovn"):
            text = self.query(command, at(18, 30))
            self.assertIn("222👉6:41pm", text)
            self.assertIn("908👉7:18pm", text)
        self.assertIn("暂停接单", self.query("/list 222", at(18, 30)))
        self.assertEqual(self.db.available_codes(at(18, 41), 60), ["222"])
        self.assertEqual(self.db.available_codes(at(19, 18), 60), ["222", "908"])
        self.assertFalse(self.db.overnight_orders(fixture.DAY))
        for text in ("Can I go eat 1 hour?", "customer go eat 1 hour", "ไปกินข้าว", "กินข้าวแล้ว"):
            self.assertIsNone(booking.parse_work_resume(text, int(at(18).timestamp())))

    def test_multilingual_meal_duration_and_translated_original(self):
        posted = int(at(16, 5, 38).timestamp())
        for raw, minutes in (("我去吃饭半个小时", 30), ("我去吃飯，一個半小時後回來", 90),
                             ("我去吃饭三十分钟", 30), ("Saya pergi makan satu jam", 60),
                             ("makan dulu setengah jam", 30), ("Saya rehat makan 45 minit", 45),
                             ("I'm going out to eat for an hour.", 60)):
            with self.subTest(raw=raw):
                self.assertEqual(booking.parse_work_resume(raw, posted), (posted // 60 * 60 + minutes*60, False))
        msg = dict(chat=dict(id=WORK, type="supergroup"), date=posted, message_id=24,
                   text="Je vais manger pendant une heure", **{"from": {"id": 75}})
        self.db.translated_meal_break(msg, lambda raw: "I'm going to eat for one hour.")
        self.db.translated_meal_break(msg, lambda raw: "I'm going to eat for one hour.")
        self.assertNotIn("222", self.db.available_codes(at(17, 4), 60))
        self.assertIn("222", self.db.available_codes(at(17, 5), 60))
        self.assertEqual(self.db._db.execute("SELECT count(*) FROM work_resume_updates").fetchone()[0], 1)
        for bad in ("顾客去吃饭半小时", "我一个小时后才去吃饭", "boleh pergi makan 1 jam?", "I will eat in one hour"):
            self.assertIsNone(booking.parse_work_resume(bad, posted))
        for other in (dict(msg, text="/now"), dict(msg, forward_date=posted),
                      dict(msg, **{"from": {"id": 5, "is_bot": True}})):
            self.db.translated_meal_break(other, lambda raw: self.fail("not an original notice"))
        self.db.translated_meal_break(dict(msg, message_id=25, text="我先去吃饭"), lambda raw: self.fail())
        self.assertFalse(self.db.open_order_reviews(fixture.DAY))
        self.assertTrue(self.db.pending_delay("222", posted))

    def test_ask_in_original_topic_and_use_authors_answer(self):
        self.send("我生病了，要休息", 10, at(17, 5), topic=21)
        self.send("我生病了，要休息", 10, at(17, 5), topic=21)
        self.assertNotIn("222", self.db.available_codes(at(17, 10), 60))
        self.assertNotIn("222", dict(self.db.overnight_codes(at(17, 10))))
        self.assertIn("等待本人回复", self.query("/list 222", at(17, 6)))
        boards = booking._LiveAvailabilityBoards(self.db, booking.Telegram("test"), fixture.OWNER, "test")
        self.wire.reset_mock()
        boards.ask_pending_delays(at(17, 6))
        boards.ask_pending_delays(at(17, 7))
        self.assertEqual(self.wire.call_count, 1)
        payload = self.wire.call_args.args[1]
        self.assertEqual((payload["chat_id"], payload["reply_parameters"]["message_id"],
                          payload["message_thread_id"]), (WORK, 10, 21))
        self.send("30分钟", 11, at(17, 10), topic=21, **{"from":{"id":321}})
        self.send("30分钟", 12, at(17, 10), topic=22)
        self.assertTrue(self.db.pending_delay("222", int(at(17, 11).timestamp())))
        self.send("半个小时", 13, at(17, 12), topic=21, reply_to_message={
            "chat":{"id":WORK},"message_id":123})
        self.assertNotIn("222", self.db.available_codes(at(17, 34), 60))
        self.assertIn("222", self.db.available_codes(at(17, 35), 60))
        self.assertFalse(self.db.open_order_reviews(fixture.DAY))

    def test_delay_with_time_and_early_return(self):
        self.send("Saya ada urusan", 10, at(14))
        self.send("8pm", 11, at(14, 5))
        self.assertNotIn("222", self.db.available_codes(at(19,59),60))
        self.assertIn("222", self.db.available_codes(at(20),60))
        self.send("我回来了", 12, at(18))
        self.assertIn("222", self.db.available_codes(at(18),60))
        self.send("我有事，晚上9点开工", 13, at(18,10))
        self.assertFalse(self.db.pending_delay("222", int(at(18,15).timestamp())))
        self.assertNotIn("222", self.db.available_codes(at(20),60))
        self.assertIn("222", self.db.available_codes(at(21),60))
        for text in ("客户生病了", "I'm not sick", "你生病了吗", "如果我堵车了", "I am sick of the food"):
            self.assertFalse(booking._delay_notice(text)[0])

    def test_food_errand_waits_until_worker_returns(self):
        self.send("i go buy food,come back i tell you", 10, at(18, 57))
        self.assertTrue(self.db.pending_delay("222", int(at(19).timestamp())))
        self.send("come back already ka", 11, at(19, 20))
        for text in ("Just come back ka", "I came back already", "我回来了", "saya dah balik"):
            self.assertTrue(booking._BACK_NOW.fullmatch(text))
        for text in ("I will come back", "come back already?", "when I come back I tell you"):
            self.assertFalse(booking._BACK_NOW.fullmatch(text))
        self.assertFalse(self.db.pending_delay("222", int(at(19, 20).timestamp())))
        self.assertIn("222", self.db.available_codes(at(19, 20), 60))

    def test_screenshot_extension_starts_on_later_human_checkin(self):
        old_checkin = {'message_id': 3, 'text': 'In1.4', 'from': {'id': 75},
                       'date': int(at(11, 5).timestamp()), 'chat': {'id': WORK, 'type': 'supergroup'}}
        self.send('Customer extend 6hrs3s 800', 10, at(11, 32), reply_to_message=old_checkin)
        self.assertEqual(self.query('/now', at(11, 35)), 'Now\n🇹🇭 222/908')
        self.send('In job 1st 🍭', 11, at(11, 41))
        self.send('In1.3', 12, at(11, 42, 37))
        self.send('In1.3', 12, at(11, 42, 37))  # identical Telegram update
        self.send('In', 13, at(11, 52))
        self.send('Customer extend 6hrs3s 800', 10, at(11, 32), reply_to_message=old_checkin)
        self.send('in', 14, at(12, 5))
        rows = self.db.upcoming('222', at(11))
        self.assertEqual([(r.start, r.end) for r in rows], [(at(11, 42), at(17, 42))])
        self.assertEqual(self.db.overnight_orders(fixture.DAY), [])
        for command in ('/now', '/times 12pm', '/ovn'):
            with self.subTest(command=command):
                self.assertEqual(self.query(command, at(12)).splitlines()[1:],
                                 ['🇹🇭 908', '🇹🇭 222👉5:42pm'])
        self.assertIn('12pm-5.42pm  booking', self.query('/list 222', at(12)))
        self.assertEqual(self.query('/now', at(17, 42)), 'Now\n🇹🇭 222/908')

    def test_pending_survives_restart_and_only_accepts_direct_checkin_in_the_same_group(self):
        self.send('extend 6h', 10, at(11, 32))
        self.host = source.Host()
        self.db = booking.install(self.host, fixture.OWNER)
        self.addCleanup(self.db.close)
        self.send('in', 11, at(11, 33), chat=OTHER_WORK)
        self.send('In1.3', 12, at(11, 34), **{'from': {'id': 55, 'is_bot': True}})
        self.send('In1.3', 13, at(11, 35), forward_origin={'type': 'user'})
        self.send('🇬🇧 English → 🇹🇭 Thai:\nIn1.3', 14, at(11, 36))
        self.send('in', 15, at(11, 37), edited=True)
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.assertEqual(self.db.upcoming('908', at(11)), [])
        self.send('IN', 16, at(11, 42))
        self.assertEqual([(r.start, r.end) for r in self.db.upcoming('222', at(11))],
                         [(at(11, 42), at(17, 42))])

    def test_cancelling_original_extension_releases_time_and_replay_stays_cancelled(self):
        original = {'message_id': 10, 'chat': {'id': WORK, 'type': 'supergroup'},
                    'from': {'id': 9}, 'date': int(at(11, 32).timestamp()), 'text': 'extend 6h'}
        self.send('extend 6h', 10, at(11, 32))
        self.send('in', 11, at(11, 42))
        self.assertEqual(len(self.db.upcoming('222', at(11))), 1)
        self.send('cc', 12, at(11, 45), reply_to_message=original)
        self.send('extend 6h', 10, at(11, 32))
        self.send('in', 11, at(11, 42))  # Telegram redelivers the original check-in.
        self.assertEqual(self.db.upcoming('222', at(11)), [])
        self.assertEqual(self.query('/now', at(12)), 'Now\n🇹🇭 222/908')

        # A newly sent signal has its own timestamp, even after an earlier cancellation.
        self.send('start', 13, at(11, 50))
        self.assertIn('222👉12:50pm', self.query('/now', at(12)))

    def test_actual_checkin_and_existing_appointments_all_keep_their_times(self):
        self.send('222 11.15am 250', 3, at(11))
        self.send('222 2pm 300', 4, at(11, 2))
        before = self.db.upcoming('222', at(11))
        self.assertEqual(len(before), 2)
        self.send('extend 6h', 10, at(11, 32))
        self.wire.reset_mock()
        self.send('in', 11, at(11, 42))
        after = self.db.upcoming('222', at(11))
        self.assertEqual([row for row in after if row.id in {b.id for b in before}], before)
        self.assertEqual([(r.start, r.end) for r in after if r.id not in {b.id for b in before}],
                         [(at(11, 42), at(17, 42))])
        notices = [call.args[1]['text'] for call in self.wire.call_args_list
                   if call.args[0] == 'sendMessage' and call.args[1].get('chat_id') == WORK]
        self.assertTrue(any('overlaps' in text for text in notices),
                        'the work group needs a warning about the 2pm appointment')
        self.assertIn('222👉5:42pm', self.query('/now', at(12)))
