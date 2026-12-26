import unittest
from datetime import timedelta

import test_work_overnight as work


class WorkerRecordReply(unittest.TestCase):
    setUp = work.TestWorkOvernight.setUp
    original = work.TestWorkOvernight.original
    count = work.TestWorkOvernight.count

    def target(self, **changes):
        # The owner is backfilling on a later date than the original worker message.
        sent = (work.NOW - timedelta(days=1)).replace(hour=20, minute=55)
        return {"chat": {"id": work.GROUP}, "message_id": 17, "date": int(sent.timestamp()),
                "from": {"id": 123}, "text": "Mic\nT71 915pm 250", **changes}

    def record(self, target, mid=18, **changes):
        self.original("/record", mid=mid, owner=True, reply_to_message=target, **changes)

    def test_original_anchor_and_clock_survive_replay_and_cancel(self):
        target = self.target()
        self.record(target)
        row = self.db.lookup(work.GROUP, 17)
        start = (work.NOW - timedelta(days=1)).replace(hour=21, minute=15)
        self.assertEqual((row.start, row.end, row.state, row.target_message),
                         (start, start + timedelta(hours=1), "sent", 17))
        self.assertIn("已登记", self.wire.call_args.args[1]["text"])
        self.record(target, 19)
        self.assertEqual(self.count(), 1)
        self.original("cc", mid=20, reply_to_message=target)
        self.assertEqual(self.db.get(row.id).state, "cancelled")
        self.record(target, 21)
        self.assertEqual(self.db.get(row.id).state, "cancelled")
        self.assertEqual(self.count(), 1)

    def test_owner_original_and_destination_are_required(self):
        target = self.target()
        self.original("/record", mid=18, owner=False, reply_to_message=target)
        self.original("/record", mid=19, owner=True, via_bot={"id": 2}, reply_to_message=target)
        for i, invalid in enumerate([
                self.target(chat={"id": work.SOURCE}), self.target(forward_origin={"type": "user"}),
                self.target(**{"from": {"id": 3, "is_bot": True}}),
                self.target(text="T99 915pm 250"), self.target(text="T71 915pm 250 8h OVN"),
                self.target(text="Mic\nT71 915pm 250?"), self.target(message_id=80),
                self.target(text="cc"), self.target(text="Now up")], start=20):
            self.record(invalid, i)
        self.assertEqual(self.count(), 0)

    def test_existing_sp_booking_is_matched_and_cancellable_by_original(self):
        sent = work.NOW.replace(hour=19, minute=0)
        self.host.dispatch("/record T71 9:15pm 250 1h", chat=work.SOURCE, owner=True, forum=False)
        row = self.db.lookup(work.SOURCE, 1)
        target = self.target(date=int(sent.timestamp()))
        self.record(target)
        self.assertEqual(self.count(), 1)
        self.assertTrue(self.db.has_work_confirmation(work.GROUP, 17))
        self.original("取消", mid=19, reply_to_message=target)
        self.assertEqual(self.db.get(row.id).state, "cancelled")

    def test_direct_author_can_repair_own_original_including_dual_role_chat(self):
        for source_too in (False, True):
            if source_too:
                self.db.add_source(work.GROUP)
            tid = 31 if source_too else 17
            target = self.target(message_id=tid, text="T71 11pm 250" if source_too else "Mic\nT71 915pm 250")
            self.original("/record", mid=tid+1, reply_to_message=target)
            self.assertIsNone(self.db.lookup(work.GROUP, tid))  # unrelated sender
            self.original("/record", mid=tid+2, reply_to_message=target, **{"from": target["from"]})
            self.assertEqual(self.db.lookup(work.GROUP, tid).state, "sent")
        self.original("/record T71 11am 50 1h", mid=90, **{"from": target["from"]})
        self.assertEqual(self.count(), 2)
