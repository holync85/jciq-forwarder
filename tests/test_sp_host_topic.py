import ast
import base64
import json
import re
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


def host_functions():
    # Load the actual handlers without starting the production Telegram poller.
    path = Path(__file__).resolve().parents[1] / "app.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = {"update_target", "get_chat_topic_key", "topic_command_for_bot", "is_sp_forum_topic", "set_passive_sp_topic",
             "settopic", "local_sp_topic", "removetopic", "is_admin_or_owner"}
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    for function in functions:
        function.decorator_list.clear()
    context = {
        "json": json, "base64": base64, "re": re, "sqlite3": sqlite3,
        "GITHUB_REPO": "test/repo", "GITHUB_TOKEN": "test-only", "CONFIG_FILE": "targets.json",
        "requests": SimpleNamespace(get=Mock(), put=Mock(), RequestException=OSError),
        "SOURCE_CHAT_IDS": {"1": -11, "2": -12}, "OWNER_ID": 71, "is_admin": Mock(return_value=True),
        "bot": Mock(), "booking_ledger": Mock(), "load_targets": Mock(),
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), context)
    return context


def blob(data, sha="v1"):
    return SimpleNamespace(status_code=200, json=lambda: {
        "sha": sha, "content": base64.b64encode(json.dumps(data).encode()).decode(),
    })


def response(code):
    return SimpleNamespace(status_code=code)


def message(command="/settopic 1", title="🌈🌈F3", user=31, topic=56):
    data = {
        "chat": {"id": -123, "title": title, "type": "supergroup", "is_forum": True},
        "from": {"id": user, "is_bot": False}, "text": command, "is_topic_message": True,
        "message_thread_id": topic,
    }
    return SimpleNamespace(json=data, text=command, chat=SimpleNamespace(**data["chat"]),
                           from_user=SimpleNamespace(id=user), message_thread_id=topic)


class TestSPHostTopic(unittest.TestCase):
    def setUp(self):
        self.host = host_functions()
        self.web = self.host["requests"]
        self.ledger = self.host["booking_ledger"].set_ovn_topic_for_group
        self.ledger.return_value = "added"
        self.reply = self.host["bot"].reply_to
        self.target = {"source": "1", "chat_id": -123, "topic_id": 56}
        self.key = "-123_56"

    def test_settopic_already_present_verifies_then_enrolls_without_writing(self):
        self.web.get.return_value = blob({self.key: self.target})
        msg = message()
        self.host["settopic"](msg)
        self.web.put.assert_not_called()
        self.ledger.assert_called_once_with(msg.json, enabled=True)
        self.assertIn("OVN 来源匹配", self.reply.call_args.args[1])

    def test_conflict_keeps_concurrent_mapping_on_add_and_remove(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                original = {self.key: self.target} if remove else {}
                self.web.get.side_effect = [blob(original), blob(dict(original, other=3), sha="v2")]
                self.web.put.side_effect = [response(409), response(200)]
                cmd = "removetopic" if remove else "settopic"
                msg = message("/removetopic" if remove else "/settopic 1")
                self.host[cmd](msg)
                put = self.web.put.call_args.kwargs["json"]
                self.assertEqual(put["sha"], "v2")
                applied = json.loads(base64.b64decode(put["content"]))
                self.assertEqual(applied, {"other": 3} if remove else {self.key: self.target, "other": 3})
                self.assertEqual(self.ledger.call_count, 0 if remove else 1)
                self.ledger.reset_mock()

    def test_read_or_put_failure_never_enrolls_or_acknowledges_success(self):
        for read, writes in ((response(503), 0), (blob([]), 0), (blob({}, sha=""), 0), (blob({}), 1)):
            with self.subTest(read=read):
                self.web.get.return_value = read
                self.web.put.return_value = response(403)
                self.host["settopic"](message())
                self.assertEqual(self.web.put.call_count, writes)
                self.web.put.reset_mock()
                self.ledger.assert_not_called()
                self.assertIn("未确认", self.reply.call_args.args[1])

    def test_settopic_other_feed_other_group_or_general_remain_media_only(self):
        for msg in (message("/settopic 2"), message(title="普通群"), message(topic=1)):
            self.web.get.return_value = blob({})
            self.web.put.return_value = response(200)
            self.host["settopic"](msg)
            self.assertIn("Topic added", self.reply.call_args.args[1])
            self.assertNotIn("OVN", self.reply.call_args.args[1])
            self.ledger.assert_not_called()

    def test_ordinary_member_and_anonymous_sender_cannot_enroll(self):
        self.host["is_admin"].return_value = False
        self.host["settopic"](message())
        self.web.get.assert_not_called()
        self.host["local_sp_topic"](message("/sp"))
        self.host["load_targets"].assert_not_called()
        self.host["is_admin"].return_value = True
        msg = message("/sp")
        msg.json["sender_chat"] = {"id": -123}
        self.host["local_sp_topic"](msg)
        self.host["load_targets"].assert_not_called()
        self.ledger.assert_not_called()

    def test_local_admin_can_toggle_only_verified_own_feed(self):
        self.host["bot"].get_me.return_value.username = "jciq_bot"
        self.host["load_targets"].return_value = {self.key: self.target}
        for command, enable in (("/sp@jciq_bot", True), ("/unsp", False)):
            msg = message(command)
            self.ledger.return_value = "added" if enable else "removed"
            self.host["local_sp_topic"](msg)
            self.ledger.assert_called_once_with(msg.json, enabled=enable)
            self.ledger.reset_mock()
        self.host["local_sp_topic"](message("/sp@different_bot"))
        self.ledger.assert_not_called()
        for invalid in ({"other": self.target}, {self.key: dict(self.target, source="2")},
                        {self.key: dict(self.target, topic_id=75)}, {self.key: dict(self.target, chat_id=-222)}):
            self.host["load_targets"].return_value = invalid
            self.host["local_sp_topic"](message("/sp"))
            self.ledger.assert_not_called()
            self.assertIn("/settopic 1", self.reply.call_args.args[1])

    def test_commands_for_other_bots_are_ignored_before_auth_or_writes(self):
        self.host["bot"].get_me.return_value.username = "jciq_bot"
        for name, command in (("local_sp_topic", "/sp@anotherbot"),
                              ("local_sp_topic", "/unsp@anotherbot"),
                              ("settopic", "/settopic@anotherbot 1"),
                              ("removetopic", "/removetopic@anotherbot")):
            self.host[name](message(command))
        self.host["is_admin"].assert_not_called()
        self.host["load_targets"].assert_not_called()
        self.web.get.assert_not_called()
        self.web.put.assert_not_called()
        self.ledger.assert_not_called()
        self.reply.assert_not_called()

    def test_native_forum_status_and_thread_required(self):
        for field in ("is_forum", "is_topic_message", "message_thread_id"):
            msg = message("/sp")
            record = msg.json["chat"] if field == "is_forum" else msg.json
            del record[field]
            self.host["local_sp_topic"](msg)
        self.ledger.assert_not_called()
        self.host["load_targets"].assert_not_called()
        self.host["is_admin"].assert_not_called()

    def test_unavailable_db_acknowledges_media_separately(self):
        self.web.get.return_value = blob({self.key: self.target})
        self.ledger.side_effect = sqlite3.OperationalError("database locked")
        self.host["settopic"](message())
        self.assertIn("Topic added", self.reply.call_args.args[1])
        self.assertIn("未确认", self.reply.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
