import os
import json
import time
import base64
import re
import sqlite3
import requests
import telebot
import threading

from collections import defaultdict
from telebot.types import InputMediaPhoto, InputMediaVideo
import html

from google.cloud import translate
from google.oauth2 import service_account

BOT_TOKEN = os.getenv("BOT_TOKEN")
OWNER_ID = 6527570402

GITHUB_TOKEN = os.getenv("GITHUB_TOKEN")
GITHUB_REPO = os.getenv("GITHUB_REPO")

SOURCE_CHAT_IDS = {
    "1": int(os.getenv("SOURCE_CHAT_ID_1")),
    "2": int(os.getenv("SOURCE_CHAT_ID_2")),
    "3": int(os.getenv("SOURCE_CHAT_ID_3")),
    "4": int(os.getenv("SOURCE_CHAT_ID_4")),
    "5": int(os.getenv("SOURCE_CHAT_ID_5")),
}

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=50)

from sp_booking_plugin import install as install_sp_booking
booking_ledger = install_sp_booking(bot, owner_id=OWNER_ID)

CONFIG_FILE = "targets.json"
TRANSLATE_FILE = "translate_settings.json"
DELETE_MAP_FILE = "delete_map.json"
TOPIC_LOG_FILE = "topic_logs.json"
ALBUM_MAP_FILE = "album_map.json"

albums = defaultdict(list)
timers = {}

sent_albums = set()
sending_albums = set()

delete_map_lock = threading.Lock()
topic_log_lock = threading.Lock()
album_map_lock = threading.Lock()

ALBUM_DELAY = 25.0
DELETE_RANGE = 100
DELETE_SLEEP = 0.05
TRANSLATE_SLEEP = 0.15
FORWARD_SLEEP = 0.05
TRANSLATE_MAX_LENGTH = 1200

GOOGLE_APPLICATION_CREDENTIALS_JSON = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON")

translate_client = None
translate_cache = {}
translate_cache_lock = threading.Lock()
last_translate_error = None

translate_parent = None

try:
    if GOOGLE_APPLICATION_CREDENTIALS_JSON:
        credentials_info = json.loads(GOOGLE_APPLICATION_CREDENTIALS_JSON)
        credentials = service_account.Credentials.from_service_account_info(
            credentials_info
        )

        translate_client = translate.TranslationServiceClient(
            credentials=credentials
        )

        project_id = credentials_info.get("project_id")
        translate_parent = f"projects/{project_id}/locations/global"

        print("✅ Google Cloud Translation V3 connected", translate_parent)
    else:
        print("⚠️ GOOGLE_APPLICATION_CREDENTIALS_JSON not set. Auto translate disabled.")
except Exception as e:
    translate_client = None
    translate_parent = None
    print("Google Cloud Translation init error:", e)

IGNORE_FORWARD_PREFIXES = (
    "/tdel",
    "/tdelalbum",
    "/tclearall",
    "/tclearfull",
    "/usource",
    "/listtopic",
    "/udelete",
    "/uclearall",
    "/del",
    "/delalbum",
    "/clearall",
    "/clearfull",
    "/clearsource",
    "/settopic",
    "/listtopic",
    "/removetopic",
    "/removetoppic",
    "/autothai",
    "/autovi",
)

IGNORE_FORWARD_KEYWORDS = (
    "TDEL LINKED DONE",
    "TDEL DONE",
    "TDELALBUM DONE",
    "TOPIC DEL DONE",
    "TOPIC ALBUM DELETE DONE",
    "TOPIC CLEARALL DONE",
    "TOPIC CLEARFULL DONE",
    "SOURCE ",
    "USERBOT DELETE DONE",
    "USERBOT CLEARALL DONE",
    "UCLEARALL DONE",
    "Deleted linked messages",
    "Album deleted",
    "Current topic cleared",
    "FULL GROUP CLEAR DONE",
    "Clear source",
    "Deleted:",
    "Failed:",
    "Linked targets:",
    "Checked topics:",
)


def should_ignore_forward(message):
    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()

    if not text:
        return False

    lower_text = text.lower()

    if lower_text.startswith("/"):
        return True

    for prefix in IGNORE_FORWARD_PREFIXES:
        if lower_text.startswith(prefix.lower()):
            return True

    for word in IGNORE_FORWARD_KEYWORDS:
        if word.lower() in lower_text:
            return True

    return False


def github_get_file(path):
    try:
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
        headers = {"Authorization": f"token {GITHUB_TOKEN}"}
        r = requests.get(url, headers=headers)

        if r.status_code == 200:
            data = r.json()
            content = base64.b64decode(data["content"]).decode("utf-8")
            return json.loads(content)

    except Exception as e:
        print("GitHub get error:", e)

    return {}


def github_save_file(path, content_json):
    try:
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
        headers = {"Authorization": f"token {GITHUB_TOKEN}"}

        old_sha = None
        r = requests.get(url, headers=headers)

        if r.status_code == 200:
            old_sha = r.json()["sha"]

        content = base64.b64encode(
            json.dumps(content_json, indent=2).encode()
        ).decode()

        payload = {
            "message": f"Update {path}",
            "content": content,
            "branch": "main"
        }

        if old_sha:
            payload["sha"] = old_sha

        requests.put(url, headers=headers, json=payload)

    except Exception as e:
        print("GitHub save error:", e)


def load_targets():
    return github_get_file(CONFIG_FILE)


def update_target(key, target):
    """Change one mapping against the same GitHub revision that we read."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{CONFIG_FILE}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}"}
    attempted_removal = False
    for _ in range(3):
        try:
            read = requests.get(url, params={"ref": "main"}, headers=headers, timeout=10)
            if read.status_code != 200:
                return None
            blob = read.json()
            sha = blob["sha"]
            targets = json.loads(base64.b64decode(blob["content"]))
            if not isinstance(targets, dict) or not isinstance(sha, str) or not sha:
                return None
            if target is None:
                if key not in targets:
                    return attempted_removal, len(targets)
                del targets[key]
                attempted_removal = True
            else:
                if targets.get(key) == target:
                    return True, len(targets)
                targets[key] = target
            content = base64.b64encode(json.dumps(targets, indent=2).encode()).decode()
            payload = {"message": f"Update {CONFIG_FILE}", "branch": "main",
                       "sha": sha, "content": content}
            saved = requests.put(url, headers=headers, json=payload, timeout=10)
        except requests.RequestException:
            continue
        except (KeyError, TypeError, ValueError):
            return None
        if saved.status_code in (200, 201):
            return True, len(targets)
        if saved.status_code != 409:
            return None
    return None


def load_translate_settings():
    return github_get_file(TRANSLATE_FILE)


def save_translate_settings(data):
    github_save_file(TRANSLATE_FILE, data)


def load_delete_map():
    return github_get_file(DELETE_MAP_FILE)


def save_delete_map(data):
    github_save_file(DELETE_MAP_FILE, data)


def load_topic_logs():
    return github_get_file(TOPIC_LOG_FILE)


def save_topic_logs(data):
    github_save_file(TOPIC_LOG_FILE, data)


def load_album_map():
    return github_get_file(ALBUM_MAP_FILE)


def save_album_map(data):
    github_save_file(ALBUM_MAP_FILE, data)


def save_delete_records(records):
    if not records:
        return

    with delete_map_lock:
        data = load_delete_map()

        for r in records:
            key = f"{r['source_chat_id']}:{r['source_msg_id']}"

            if key not in data:
                data[key] = []

            data[key].append({
                "chat_id": r["target_chat_id"],
                "message_id": r["target_msg_id"]
            })

        save_delete_map(data)


def save_topic_messages(records):
    if not records:
        return

    with topic_log_lock:
        logs = load_topic_logs()

        for r in records:
            key = f"{r['chat_id']}:{r['topic_id']}"

            if key not in logs:
                logs[key] = []

            logs[key].append(r["message_id"])

        save_topic_logs(logs)


def save_album_record(source_chat_id, source_media_group_id, source_message_ids, target_records):
    with album_map_lock:
        data = load_album_map()

        key = f"{source_chat_id}:{source_media_group_id}"

        data[key] = {
            "source_chat_id": source_chat_id,
            "source_media_group_id": source_media_group_id,
            "source_message_ids": source_message_ids,
            "targets": target_records
        }

        save_album_map(data)


def get_delete_count(message):
    args = message.text.split()
    delete_count = DELETE_RANGE

    if len(args) >= 2:
        try:
            delete_count = int(args[1])
        except:
            delete_count = DELETE_RANGE

    if delete_count < 1:
        delete_count = DELETE_RANGE

    if delete_count > 1000:
        delete_count = 1000

    return delete_count


def get_chat_topic_key(message):
    topic_id = getattr(message, "message_thread_id", 0)
    return f"{message.chat.id}_{topic_id}"


def is_admin(chat_id, user_id):
    try:
        admins = bot.get_chat_administrators(chat_id)
        return any(admin.user.id == user_id for admin in admins)
    except:
        return False


def is_admin_or_owner(message):
    return (
        is_admin(message.chat.id, message.from_user.id)
        or message.from_user.id == OWNER_ID
    )


def has_thai(text):
    return any("\u0E00" <= c <= "\u0E7F" for c in text)


def has_chinese(text):
    return any("\u4e00" <= c <= "\u9fff" for c in text)


def has_english(text):
    return any(c.isalpha() and ord(c) < 128 for c in text)


def has_vietnamese(text):
    chars = "ăâđêôơưáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ"
    return any(c in chars for c in text.lower())


def split_long_text(text, max_length=450):
    if len(text) <= max_length:
        return [text]

    parts = []
    current = ""

    lines = text.split("\n")

    for line in lines:
        if len(line) > max_length:
            if current.strip():
                parts.append(current.strip())
                current = ""

            for i in range(0, len(line), max_length):
                parts.append(line[i:i + max_length])

        elif len(current) + len(line) + 1 <= max_length:
            current += line + "\n"

        else:
            if current.strip():
                parts.append(current.strip())
            current = line + "\n"

    if current.strip():
        parts.append(current.strip())

    return parts


def should_skip_translate_text(text):
    if not text:
        return True

    t = text.strip()
    upper = t.upper()

    if t.startswith("/"):
        return True

    skip_keywords = (
        "TOTAL CASH",
        "TOTAL",
        "JOB",
        "JOBS",
        "BALANCE",
        "PAID",
        "PAYMENT",
        "DELETED:",
        "FAILED:",
        "TDEL",
        "TDELALBUM",
        "SOURCE ",
        "CLEAR DONE",
        "USERBOT",
        "LINKED TARGETS",
    )

    for word in skip_keywords:
        if word in upper:
            return True

    # Too short and only symbols/numbers are not useful to translate.
    letters = [c for c in t if c.isalpha()]
    if len(letters) < 2:
        return True

    return False


def translate_text(text, source, target):
    if not translate_client or not translate_parent:
        return None

    if should_skip_translate_text(text):
        return None

    try:
        time.sleep(TRANSLATE_SLEEP)

        code_map = {
            "th": "th",
            "vi": "vi",
            "en": "en",
            "zh-CN": "zh-CN",
            "auto": None
        }

        source_lang = code_map.get(source, source)
        target_lang = code_map.get(target, target)

        cache_key = f"{source_lang}->{target_lang}:{text}"

        with translate_cache_lock:
            if cache_key in translate_cache:
                return translate_cache[cache_key]

        parts = split_long_text(text, TRANSLATE_MAX_LENGTH)
        translated_parts = []

        for part in parts:
            request = {
                "parent": translate_parent,
                "contents": [part],
                "mime_type": "text/plain",
                "target_language_code": target_lang
            }

            if source_lang:
                request["source_language_code"] = source_lang

            response = translate_client.translate_text(request=request)

            if response.translations:
                translated = response.translations[0].translated_text
                translated = html.unescape(translated)
                translated_parts.append(translated)

            time.sleep(TRANSLATE_SLEEP)

        final_text = "\n".join(translated_parts).strip()

        if not final_text:
            return None

        with translate_cache_lock:
            if len(translate_cache) > 3000:
                translate_cache.clear()
            translate_cache[cache_key] = final_text

        return final_text

    except Exception as e:
        global last_translate_error
        last_translate_error = repr(e)
        print("Google translate error:", repr(e))
        return None

if booking_ledger is not None:
    booking_ledger.shift_translator = lambda raw: translate_text(raw, "auto", "en")


def translate_to_chinese_better(text, source):
    en = translate_text(text, source, "en")
    zh = translate_text(text, source, "zh-CN")
    return en, zh


def run_auto_translate(message):
    threading.Thread(
        target=auto_translate,
        args=(message,),
        daemon=True
    ).start()


def auto_translate(message):
    # Use current message text for normal auto-translate.
    current_text = (getattr(message, "text", None) or "").strip()

    if current_text.startswith("/"):
        return

    if booking_ledger is not None:
        try:
            booking_ledger.translated_meal_break(message.json, lambda raw: translate_text(raw, "auto", "en"))
        except Exception as error:
            print("Meal translation unavailable:", type(error).__name__)

    settings = load_translate_settings()
    key = get_chat_topic_key(message)
    mode = settings.get(key, {})

    if not mode.get("thai") and not mode.get("vi"):
        return

    try:
        # ✅ OPTION 1: Reply translate
        # If user replies to an old message, translate the replied message content.
        if getattr(message, "reply_to_message", None):
            reply_text = (
                getattr(message.reply_to_message, "text", None)
                or getattr(message.reply_to_message, "caption", None)
                or ""
            ).strip()

            if reply_text and not reply_text.startswith("/") and not should_skip_translate_text(reply_text):
                if mode.get("thai"):
                    if has_thai(reply_text):
                        en, zh = translate_to_chinese_better(reply_text, "th")

                        if en or zh:
                            reply_text_out = "🇹🇭 Thai\n\n"
                            if en:
                                reply_text_out += f"🇬🇧 English:\n{en}\n\n"
                            if zh:
                                reply_text_out += f"🇨🇳 中文:\n{zh}"

                            bot.reply_to(message, reply_text_out.strip())
                            return

                    elif has_chinese(reply_text):
                        th = translate_text(reply_text, "zh-CN", "th")

                        if th:
                            bot.reply_to(message, f"🇨🇳 中文 → 🇹🇭 Thai:\n{th}")
                            return

                    elif has_english(reply_text):
                        th = translate_text(reply_text, "en", "th")

                        if th:
                            bot.reply_to(message, f"🇬🇧 English → 🇹🇭 Thai:\n{th}")
                            return

                if mode.get("vi"):
                    if has_vietnamese(reply_text):
                        en, zh = translate_to_chinese_better(reply_text, "vi")

                        if en or zh:
                            reply_text_out = "🇻🇳 Vietnamese\n\n"
                            if en:
                                reply_text_out += f"🇬🇧 English:\n{en}\n\n"
                            if zh:
                                reply_text_out += f"🇨🇳 中文:\n{zh}"

                            bot.reply_to(message, reply_text_out.strip())
                            return

                    elif has_chinese(reply_text):
                        vi = translate_text(reply_text, "zh-CN", "vi")

                        if vi:
                            bot.reply_to(message, f"🇨🇳 中文 → 🇻🇳 Vietnamese:\n{vi}")
                            return

                    elif has_english(reply_text):
                        vi = translate_text(reply_text, "en", "vi")

                        if vi:
                            bot.reply_to(message, f"🇬🇧 English → 🇻🇳 Vietnamese:\n{vi}")
                            return

        # ✅ Normal auto translate current new message.
        if not current_text:
            return

        text = current_text

        if should_skip_translate_text(text):
            return

        if mode.get("thai"):
            if has_thai(text):
                en, zh = translate_to_chinese_better(text, "th")

                if not en and not zh:
                    return

                reply_text = "🇹🇭 Thai\n\n"

                if en:
                    reply_text += f"🇬🇧 English:\n{en}\n\n"

                if zh:
                    reply_text += f"🇨🇳 中文:\n{zh}"

                bot.reply_to(message, reply_text.strip())

            elif has_chinese(text):
                th = translate_text(text, "zh-CN", "th")

                if not th:
                    return

                bot.reply_to(message, f"🇨🇳 中文 → 🇹🇭 Thai:\n{th}")

            elif has_english(text):
                th = translate_text(text, "en", "th")

                if not th:
                    return

                bot.reply_to(message, f"🇬🇧 English → 🇹🇭 Thai:\n{th}")

        if mode.get("vi"):
            if has_vietnamese(text):
                en, zh = translate_to_chinese_better(text, "vi")

                if not en and not zh:
                    return

                reply_text = "🇻🇳 Vietnamese\n\n"

                if en:
                    reply_text += f"🇬🇧 English:\n{en}\n\n"

                if zh:
                    reply_text += f"🇨🇳 中文:\n{zh}"

                bot.reply_to(message, reply_text.strip())

            elif has_chinese(text):
                vi = translate_text(text, "zh-CN", "vi")

                if not vi:
                    return

                bot.reply_to(message, f"🇨🇳 中文 → 🇻🇳 Vietnamese:\n{vi}")

            elif has_english(text):
                vi = translate_text(text, "en", "vi")

                if not vi:
                    return

                bot.reply_to(message, f"🇬🇧 English → 🇻🇳 Vietnamese:\n{vi}")

    except Exception as e:
        print("auto translate error:", e)


@bot.message_handler(commands=["del"])
def delete_forwarded(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Only owner can use this command.")
        return

    if not message.reply_to_message:
        bot.reply_to(message, "❌ Reply to the source message then send /del")
        return

    source_chat_id = message.reply_to_message.chat.id
    source_msg_id = message.reply_to_message.message_id

    with delete_map_lock:
        data = load_delete_map()
        key = f"{source_chat_id}:{source_msg_id}"
        targets = data.get(key, [])

    deleted = 0
    failed = 0

    for item in targets:
        try:
            bot.delete_message(item["chat_id"], item["message_id"])
            deleted += 1
            time.sleep(DELETE_SLEEP)
        except:
            failed += 1

    try:
        bot.delete_message(source_chat_id, source_msg_id)
        deleted += 1
    except:
        failed += 1

    try:
        bot.delete_message(message.chat.id, message.message_id)
    except:
        pass

    with delete_map_lock:
        data = load_delete_map()
        key = f"{source_chat_id}:{source_msg_id}"

        if key in data:
            del data[key]
            save_delete_map(data)

    bot.send_message(
        message.chat.id,
        f"✅ Deleted linked messages.\nDeleted: {deleted}\nFailed: {failed}"
    )


@bot.message_handler(commands=["delalbum"])
def delete_album(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Only owner can use this command.")
        return

    if not message.reply_to_message:
        bot.reply_to(message, "❌ Reply to any photo/video inside the album then send /delalbum")
        return

    reply = message.reply_to_message
    media_group_id = getattr(reply, "media_group_id", None)

    if not media_group_id:
        bot.reply_to(message, "❌ This message is not an album. Use /del for single message.")
        return

    source_chat_id = reply.chat.id
    key = f"{source_chat_id}:{media_group_id}"

    with album_map_lock:
        data = load_album_map()
        record = data.get(key)

    if not record:
        bot.reply_to(message, "❌ Album record not found. Maybe it was sent before /delalbum was added.")
        return

    deleted = 0
    failed = 0

    for target in record.get("targets", []):
        try:
            bot.delete_message(target["chat_id"], target["message_id"])
            deleted += 1
            time.sleep(DELETE_SLEEP)
        except:
            failed += 1

    for msg_id in record.get("source_message_ids", []):
        try:
            bot.delete_message(source_chat_id, msg_id)
            deleted += 1
            time.sleep(DELETE_SLEEP)
        except:
            failed += 1

    try:
        bot.delete_message(message.chat.id, message.message_id)
    except:
        pass

    with album_map_lock:
        data = load_album_map()
        if key in data:
            del data[key]
            save_album_map(data)

    bot.send_message(
        message.chat.id,
        f"✅ Album deleted.\nDeleted: {deleted}\nFailed: {failed}"
    )


@bot.message_handler(commands=["autothai"])
def autothai(message):
    if not is_admin_or_owner(message):
        return

    settings = load_translate_settings()
    key = get_chat_topic_key(message)
    args = message.text.split()

    if len(args) < 2:
        return

    if args[1].lower() == "on":
        settings[key] = {"thai": True}
        save_translate_settings(settings)
        bot.reply_to(message, "✅ Auto Thai translation ON")
    else:
        settings.pop(key, None)
        save_translate_settings(settings)
        bot.reply_to(message, "❌ Auto Thai translation OFF")


@bot.message_handler(commands=["autovi"])
def autovi(message):
    if not is_admin_or_owner(message):
        return

    settings = load_translate_settings()
    key = get_chat_topic_key(message)
    args = message.text.split()

    if len(args) < 2:
        return

    if args[1].lower() == "on":
        settings[key] = {"vi": True}
        save_translate_settings(settings)
        bot.reply_to(message, "✅ Auto Vietnamese translation ON")
    else:
        settings.pop(key, None)
        save_translate_settings(settings)
        bot.reply_to(message, "❌ Auto Vietnamese translation OFF")




@bot.message_handler(commands=["checkgoogle"])
def checkgoogle(message):
    if not is_admin_or_owner(message):
        return

    if translate_client and translate_parent:
        bot.reply_to(message, f"✅ Google Translate connected\n{translate_parent}")
    else:
        bot.reply_to(message, "❌ Google Translate NOT connected")


@bot.message_handler(commands=["testtranslate"])
def testtranslate(message):
    if not is_admin_or_owner(message):
        return

    global last_translate_error
    last_translate_error = None

    try:
        text = message.text.replace("/testtranslate", "", 1).strip()
        if not text:
            text = "Good morning, how are you today?"

        result = translate_text(text, "en", "th")

        if result:
            bot.reply_to(message, f"✅ Test Translate OK:\n{result}")
        else:
            err = last_translate_error or "translate_text returned None"
            bot.reply_to(message, f"❌ Test Translate failed:\n{err}")

    except Exception as e:
        bot.reply_to(message, f"❌ REAL ERROR:\n{repr(e)}")


def topic_command_for_bot(message):
    token = message.text.strip().split(maxsplit=1)[0].lower()
    _, mention, recipient = token.partition("@")
    if not mention:
        return True
    return recipient == bot.get_me().username.lower()


def is_sp_forum_topic(message):
    data = message.json
    chat = data.get("chat") or {}
    author = data.get("from") or {}
    topic = data.get("message_thread_id")
    return bool(chat.get("type") == "supergroup" and chat.get("is_forum") is True
                and re.match(r"^\s*🌈[\s\ufe0f]*🌈", chat.get("title") or "")
                and data.get("is_topic_message") is True
                and type(topic) is int and topic > 1
                and type(author.get("id")) is int and author["id"] > 0
                and not author.get("is_bot")
                and not any(data.get(k) for k in ("sender_chat", "edit_date", "via_bot",
                            "forward_origin", "forward_date", "is_automatic_forward")))


def set_passive_sp_topic(message, enabled):
    if booking_ledger is None:
        return "暂时无法连接预约记录，请稍后重试。"
    try:
        result = booking_ledger.set_ovn_topic_for_group(message.json, enabled=enabled)
    except sqlite3.Error:
        return "OVN 来源匹配设置未确认，请稍后重试。"
    if result in ("added", "present"):
        return "本话题已开启 OVN 来源匹配。"
    if result in ("removed", "absent"):
        return "已移除本话题的 SP 来源标记。"
    return ""


@bot.message_handler(commands=["settopic"])
def settopic(message):
    if not topic_command_for_bot(message) or not is_admin_or_owner(message):
        return

    args = message.text.split()

    if len(args) < 2:
        return

    source_key = args[1]

    if source_key not in SOURCE_CHAT_IDS:
        return

    target = {
        "chat_id": message.chat.id,
        "topic_id": getattr(message, "message_thread_id", 0),
        "source": source_key
    }
    saved = update_target(get_chat_topic_key(message), target)
    if saved is None:
        bot.reply_to(message, "话题配置未确认，请重发命令。")
        return

    _, total = saved
    extra = ""
    if source_key == "1" and is_sp_forum_topic(message):
        note = set_passive_sp_topic(message, enabled=True)
        if note:
            extra = "\n" + note

    bot.reply_to(
        message,
        f"✅ Topic added!\n\nChat ID: {message.chat.id}\nTopic ID: {target['topic_id']}\nSource: {source_key}\nTotal: {total}{extra}"
    )


@bot.message_handler(commands=["sp", "unsp"])
def local_sp_topic(message):
    if not topic_command_for_bot(message) or not is_sp_forum_topic(message):
        return
    if not is_admin(message.chat.id, message.from_user.id):
        return
    words = message.text.strip().lower().split()
    command = words[0].partition("@")[0]
    if len(words) != 1 or command not in ("/sp", "/unsp"):
        return
    key = get_chat_topic_key(message)
    targets = load_targets()
    target = targets.get(key) if isinstance(targets, dict) else None
    if (not isinstance(target, dict) or target.get("source") != "1"
            or target.get("chat_id") != message.chat.id
            or target.get("topic_id") != message.message_thread_id):
        bot.reply_to(message, "请在本群的 JCIQ 话题发 /settopic 1。")
        return
    note = set_passive_sp_topic(message, enabled=command == "/sp")
    if note:
        bot.reply_to(message, note)


@bot.message_handler(commands=["listtopic"])
def listtopic(message):
    if not topic_command_for_bot(message) or not is_admin_or_owner(message):
        return

    targets = load_targets()
    text = "📋 Topic List\n\n"

    for _, v in targets.items():
        text += (
            f"Chat: {v['chat_id']}\n"
            f"Topic: {v['topic_id']}\n"
            f"Source: {v['source']}\n\n"
        )

    bot.reply_to(message, text)


@bot.message_handler(commands=["removetopic", "removetoppic"])
def removetopic(message):
    if not topic_command_for_bot(message) or not is_admin_or_owner(message):
        return

    saved = update_target(get_chat_topic_key(message), None)
    if saved is None:
        bot.reply_to(message, "话题配置未确认，请重发命令。")
    elif saved[0]:
        bot.reply_to(message, "✅ Topic removed")
    else:
        bot.reply_to(message, "❌ Topic not found")


@bot.message_handler(commands=["clearall"])
def clearall(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Only owner can use this")
        return

    topic_id = getattr(message, "message_thread_id", None)

    if not topic_id:
        bot.reply_to(message, "❌ Use inside topic")
        return

    logs = load_topic_logs()
    key = f"{message.chat.id}:{topic_id}"
    msg_ids = logs.get(key, [])

    deleted = 0
    failed = 0

    bot.reply_to(
        message,
        f"🗑 Clearing CURRENT topic only...\nMessages: {len(msg_ids)}"
    )

    for msg_id in msg_ids:
        try:
            bot.delete_message(message.chat.id, msg_id)
            deleted += 1
            time.sleep(DELETE_SLEEP)
        except:
            failed += 1

    logs[key] = []
    save_topic_logs(logs)

    bot.send_message(
        message.chat.id,
        f"✅ Current topic cleared only.\nDeleted: {deleted}\nFailed: {failed}",
        message_thread_id=topic_id
    )


@bot.message_handler(commands=["clearsource"])
def clearsource(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Only owner can use this")
        return

    args = message.text.split()

    if len(args) < 2:
        bot.reply_to(message, "❌ Use: /clearsource 1 / 2 / 3 / 4")
        return

    source_key = args[1]

    if source_key not in SOURCE_CHAT_IDS:
        bot.reply_to(message, "❌ Source must be 1, 2, 3, or 4")
        return

    targets = load_targets()
    logs = load_topic_logs()

    matched = []
    deleted = 0
    failed = 0

    for _, target in targets.items():
        if str(target.get("source")) != str(source_key):
            continue

        chat_id = target.get("chat_id")
        topic_id = target.get("topic_id")
        log_key = f"{chat_id}:{topic_id}"

        msg_ids = logs.get(log_key, [])

        matched.append({
            "chat_id": chat_id,
            "topic_id": topic_id,
            "count": len(msg_ids)
        })

        for msg_id in msg_ids:
            try:
                bot.delete_message(chat_id, msg_id)
                deleted += 1
                time.sleep(DELETE_SLEEP)
            except:
                failed += 1

        logs[log_key] = []
        time.sleep(FORWARD_SLEEP)

    save_topic_logs(logs)

    bot.reply_to(
        message,
        f"✅ Clear source {source_key} done.\n"
        f"Matched topics: {len(matched)}\n"
        f"Deleted: {deleted}\n"
        f"Failed: {failed}"
    )


@bot.message_handler(commands=["clearfull"])
def clearfull(message):
    if message.from_user.id != OWNER_ID:
        bot.reply_to(message, "❌ Only owner can use this")
        return

    delete_count = get_delete_count(message)

    bot.reply_to(message, f"🗑 Clearing full group...\nRange: {delete_count}")

    deleted = 0
    failed = 0

    start_id = max(1, message.message_id - delete_count)
    end_id = message.message_id

    for msg_id in range(start_id, end_id + 1):
        try:
            bot.delete_message(message.chat.id, msg_id)
            deleted += 1
            time.sleep(DELETE_SLEEP)
        except:
            failed += 1

    bot.send_message(
        message.chat.id,
        f"✅ FULL GROUP CLEAR DONE\nDeleted: {deleted}\nFailed/Skipped: {failed}"
    )


def send_album(album_key):
    if album_key in sent_albums:
        return

    if album_key in sending_albums:
        return

    sending_albums.add(album_key)

    items = albums.pop(album_key, [])

    if album_key in timers:
        timers.pop(album_key, None)

    if not items:
        sending_albums.discard(album_key)
        return

    unique = {}

    for msg in items:
        unique[msg.message_id] = msg

    items = list(unique.values())
    items.sort(key=lambda m: m.message_id)

    items = items[:10]

    targets = load_targets()
    first = items[0]
    source_chat_id = first.chat.id
    source_media_group_id = first.media_group_id

    media = []

    caption = ""

    for x in items:
        if getattr(x, "caption", None):
            caption = x.caption
            break

    for msg in items:
        if msg.content_type == "photo":
            media.append(
                InputMediaPhoto(
                    media=msg.photo[-1].file_id,
                    caption=caption if len(media) == 0 else ""
                )
            )

        elif msg.content_type == "video":
            media.append(
                InputMediaVideo(
                    media=msg.video.file_id,
                    caption=caption if len(media) == 0 else ""
                )
            )

    if not media:
        sending_albums.discard(album_key)
        return

    delete_records = []
    topic_records = []
    album_target_records = []
    source_message_ids = [m.message_id for m in items]

    for target in targets.values():
        if SOURCE_CHAT_IDS[target["source"]] != source_chat_id:
            continue

        try:
            sent_list = bot.send_media_group(
                target["chat_id"],
                media,
                message_thread_id=target["topic_id"]
            )

            for src_msg, sent_msg in zip(items, sent_list):
                delete_records.append({
                    "source_chat_id": src_msg.chat.id,
                    "source_msg_id": src_msg.message_id,
                    "target_chat_id": sent_msg.chat.id,
                    "target_msg_id": sent_msg.message_id
                })

                topic_records.append({
                    "chat_id": sent_msg.chat.id,
                    "topic_id": target["topic_id"],
                    "message_id": sent_msg.message_id
                })

                album_target_records.append({
                    "chat_id": sent_msg.chat.id,
                    "message_id": sent_msg.message_id
                })

            time.sleep(FORWARD_SLEEP)

        except Exception as e:
            print("Album send error:", e)

    save_delete_records(delete_records)
    save_topic_messages(topic_records)

    save_album_record(
        source_chat_id,
        source_media_group_id,
        source_message_ids,
        album_target_records
    )

    sent_albums.add(album_key)
    sending_albums.discard(album_key)


@bot.message_handler(content_types=["photo", "video", "animation", "document"])
def media_handler(message):
    if should_ignore_forward(message):
        return

    run_auto_translate(message)

    media_group_id = getattr(message, "media_group_id", None)

    # =========================
    # Album: photo/video group
    # =========================
    if media_group_id:
        album_key = f"{message.chat.id}:{media_group_id}"

        if album_key in sent_albums:
            return

        exists = any(
            m.message_id == message.message_id
            for m in albums[album_key]
        )

        if not exists:
            albums[album_key].append(message)

        if album_key in timers:
            timers[album_key].cancel()

        timers[album_key] = threading.Timer(
            ALBUM_DELAY,
            send_album,
            args=[album_key]
        )
        timers[album_key].start()
        return

    # ==============================================
    # Single photo/video/animation/document forwarding
    # Save every target message ID into delete_map.json
    # so /tdel can remove all linked copies later.
    # ==============================================
    targets = load_targets()
    delete_records = []
    topic_records = []

    for target in targets.values():
        source_key = str(target.get("source"))

        if source_key not in SOURCE_CHAT_IDS:
            continue

        if SOURCE_CHAT_IDS[source_key] != message.chat.id:
            continue

        try:
            sent = None

            if message.content_type == "photo" and message.photo:
                sent = bot.send_photo(
                    chat_id=target["chat_id"],
                    photo=message.photo[-1].file_id,
                    caption=message.caption,
                    message_thread_id=target["topic_id"]
                )

            elif message.content_type == "video" and message.video:
                sent = bot.send_video(
                    chat_id=target["chat_id"],
                    video=message.video.file_id,
                    caption=message.caption,
                    supports_streaming=True,
                    message_thread_id=target["topic_id"]
                )

            elif message.content_type == "animation" and message.animation:
                sent = bot.send_animation(
                    chat_id=target["chat_id"],
                    animation=message.animation.file_id,
                    caption=message.caption,
                    message_thread_id=target["topic_id"]
                )

            elif message.content_type == "document" and message.document:
                sent = bot.send_document(
                    chat_id=target["chat_id"],
                    document=message.document.file_id,
                    caption=message.caption,
                    message_thread_id=target["topic_id"]
                )

            if sent is None:
                print(
                    "Single media skipped:",
                    message.content_type,
                    message.chat.id,
                    message.message_id
                )
                continue

            delete_records.append({
                "source_chat_id": int(message.chat.id),
                "source_msg_id": int(message.message_id),
                "target_chat_id": int(sent.chat.id),
                "target_msg_id": int(sent.message_id)
            })

            topic_records.append({
                "chat_id": int(sent.chat.id),
                "topic_id": int(target["topic_id"]),
                "message_id": int(sent.message_id)
            })

            print(
                "MEDIA MAP:",
                message.content_type,
                f"{message.chat.id}:{message.message_id}",
                "->",
                sent.chat.id,
                sent.message_id
            )

            time.sleep(FORWARD_SLEEP)

        except Exception as e:
            print(
                "Single media send error:",
                message.content_type,
                message.chat.id,
                message.message_id,
                repr(e)
            )

    if delete_records:
        save_delete_records(delete_records)
        print(
            "DELETE MAP WRITTEN:",
            f"{message.chat.id}:{message.message_id}",
            "targets:",
            len(delete_records)
        )
    else:
        print(
            "DELETE MAP EMPTY:",
            message.content_type,
            f"{message.chat.id}:{message.message_id}"
        )

    if topic_records:
        save_topic_messages(topic_records)


@bot.message_handler(func=lambda m: True)
def text_handler(message):
    if should_ignore_forward(message):
        return

    run_auto_translate(message)

    targets = load_targets()
    delete_records = []
    topic_records = []

    for target in targets.values():
        if SOURCE_CHAT_IDS[target["source"]] != message.chat.id:
            continue

        try:
            sent = bot.forward_message(
                target["chat_id"],
                message.chat.id,
                message.message_id,
                message_thread_id=target["topic_id"]
            )

            delete_records.append({
                "source_chat_id": message.chat.id,
                "source_msg_id": message.message_id,
                "target_chat_id": sent.chat.id,
                "target_msg_id": sent.message_id
            })

            topic_records.append({
                "chat_id": sent.chat.id,
                "topic_id": target["topic_id"],
                "message_id": sent.message_id
            })

            time.sleep(FORWARD_SLEEP)

        except Exception as e:
            print("Text forward error:", e)

    save_delete_records(delete_records)
    save_topic_messages(topic_records)


print("Bot running... APP_FIXED_GOOGLE_V3")

bot.infinity_polling(skip_pending=False)
