"""Booking and availability for the existing JCIQ Telegram bot. Register with install(bot)."""
import csv
import http.client
import io
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import unicodedata
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from urllib import error, parse, request


# Parse a single Telegram booking, using Malaysian civil time.

MYT = timezone(timedelta(hours=8), "MYT")
_FLAGS = re.IGNORECASE | re.ASCII
_CODE = r"[A-Z0-9][A-Z0-9_-]{0,31}"
_HEADER = re.compile(rf"(?P<code>{_CODE})[ \t]+(?P<body>[\s\S]*)", _FLAGS)
_LOOKS_LIKE_ORDER = re.compile(
    r"(?:\d{4}[-/]\d|\d{3,4}[ \t]*[ap]m\b|\d{1,2}(?:[:.]\d|[ \t]*[ap]m?\b)|\d{1,2}[ \t]+(?:RM[ \t]*)?\d)",
    _FLAGS,
)
_DURATION = r"(?P<duration>\d{1,6}(?:\.\d{1,2})?)[ \t]*(?P<unit>hours?|hrs?|h|jam|小时|minutes?|mins?|m|分钟)"
_ORDER_CLOCK = (
    r"(?:(?P<date>\d{4}-\d{2}-\d{2})[ \t]+)?"
    r"(?P<hour>\d{1,2})(?:[:.](?P<minute>\d{2})|(?P<compact_minute>\d{2})(?=[ \t]*[ap]m\b))?"
    r"(?:[ \t]*(?P<ampm>am|pm))?"
)
_BODY = re.compile(
    _ORDER_CLOCK + r"[ \t]+(?:RM[ \t]*)?(?P<amount>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
    rf"(?:[ \t]+(?P<ovn_prefix>OVN))?(?:[ \t]+{_DURATION})?(?:[ \t]+(?P<ovn_suffix>OVN))?",
    _FLAGS,
)
_ROOM_TIME_ONLY = re.compile(_ORDER_CLOCK + rf"(?:[ \t]+{_DURATION})?", _FLAGS)
_FORMAT_HINT = "请按「编号 时间 金额」写一笔预约，例如 MM 5pm 680 1h。指定日期时，请在编号和时间之间加上 YYYY-MM-DD。"
_FORMAT_HINT_EN = "Send the code, start time and amount, e.g. MM 5pm 680 1h. For a specific date, add YYYY-MM-DD between the code and time."


class OrderError(ValueError):
    """Booking-like input that requires clarification."""

    def __init__(self, message, english=None):
        super().__init__(message)
        self.english = english or message


@dataclass(frozen=True)
class Order:
    code: str
    start: datetime
    amount: str
    minutes: int | None
    overnight: bool = False


def valid_code(code: str) -> bool:
    return re.fullmatch(_CODE, code, _FLAGS) is not None


def duration_minutes(match) -> int:
    quantity = Decimal(match["duration"])
    unit = match["unit"].lower()
    if unit.startswith("h") or unit in {"jam", "小时"}:
        quantity *= 60
    if not 1 <= quantity <= 1440 or quantity != quantity.to_integral_value():
        raise OrderError("预约时长应为 1 至 1440 的整数分钟，例如 1.5h 或 90min。", "Use a duration of 1 to 1440 whole minutes, e.g. 1.5h or 90min.")
    return int(quantity)


def query_minutes(text: str, *, hint="查一小时发 /now，查两小时发 /now 2小时。") -> int:
    if not text:
        return 60
    match = re.fullmatch(_DURATION, text, _FLAGS)
    if not match:
        raise OrderError(hint)
    return duration_minutes(match)


def parse_order(text: str, sent_at: datetime, *, allow_past: bool = False, room_code: str | None = None) -> Order | None:
    """Return None for chatter and raise OrderError for a malformed order."""
    if sent_at.tzinfo is None or sent_at.utcoffset() is None:
        raise ValueError("sent_at must be timezone-aware")
    header = _HEADER.fullmatch(text.strip())
    if not header or not _LOOKS_LIKE_ORDER.match(header["body"]):
        return None
    body = _BODY.fullmatch(header["body"])
    different_code = room_code is not None and room_code != header["code"].upper()
    if not body and different_code:
        body = _ROOM_TIME_ONLY.fullmatch(header["body"])
    if not body:
        raise OrderError(_FORMAT_HINT, _FORMAT_HINT_EN)

    hour = int(body["hour"])
    minute = int(body["minute"] or body["compact_minute"] or 0)
    if minute > 59:
        raise OrderError("分钟应为 00 至 59。", "Use minutes from 00 to 59.")
    if body["ampm"]:
        if not 1 <= hour <= 12:
            raise OrderError("AM/PM 时间应为 1 至 12 点，例如 12am 或 5:30pm。", "With AM or PM, use an hour from 1 to 12, e.g. 12am or 5:30pm.")
        hour = hour % 12 + (12 if body["ampm"].lower() == "pm" else 0)
    elif body["minute"] is None or hour > 23:
        raise OrderError("请写明 AM/PM，或使用 24 小时制，例如 5pm 或 17:00。", "Include AM or PM, or use a 24-hour time, e.g. 5pm or 17:00.")

    now = sent_at.astimezone(MYT).replace(second=0, microsecond=0)
    day = now.date()
    if body["date"]:
        try:
            day = date.fromisoformat(body["date"])
        except ValueError as exc:
            raise OrderError("请检查预约日期，格式为 YYYY-MM-DD。", "Check the booking date and use YYYY-MM-DD.") from exc
    elif hour < 3 <= now.hour:
        day += timedelta(days=1)
    start = datetime.combine(day, time(hour, minute), MYT)
    if start < now and not (allow_past and body["date"]):
        raise OrderError("这个预约时间已经过去。请核对日期和时间，按「编号 YYYY-MM-DD 时间 金额」重发。", "That start time has passed. Check the date and time, then resend the code, date (YYYY-MM-DD), start time and amount.")

    minutes = duration_minutes(body) if body["duration"] is not None else None
    # A default duration can be filled in later, up to 24 hours.
    try:
        start + timedelta(minutes=minutes or 1440)
    except OverflowError as exc:
        raise OrderError("预约结束日期超出范围，请检查时间和时长。", "The end date is out of range. Please check the start time and duration.") from exc
    fields = body.groupdict()
    overnight = bool(fields.get("ovn_prefix") or fields.get("ovn_suffix"))
    code = header["code"].upper()
    amount = (fields.get("amount") or "").replace(",", "")
    if different_code and not overnight:
        code, amount = room_code, ""
    return Order(code, start, amount, minutes, overnight)


_CUSTOMER_LATE = r"(?:(?:顾客|顧客|客人|客户|客戶)\s*)?(?:还|還|尚)?[没沒](?:有)?(?:到|[来來])(?:呢)?"
_WAIT_WORDS = r"(?:[继繼][续續]|再|还在|還在)?等(?:待|一下|一会儿?|一會兒?)?|(?:please\s+)?(?:wait(?:ing)?|still waiting|keep waiting)|(?:masih )?tunggu"
_ROOM_WAIT = re.compile(
    rf"(?:(?:{_CUSTOMER_LATE}|[没沒]人[来來]|(?:the )?customer (?:is not here|has(?:n't| not) arrived)(?: yet)?|"
    rf"(?:customer|pelanggan) belum (?:sampai|datang))(?:[，,。.!！\s]*(?:{_WAIT_WORDS}))?|{_WAIT_WORDS})"
    r"(?:\s*15\s*(?:mins?|minutes?|分钟|分鐘))?[。.!！]*", _FLAGS)
_WAIT_CANCEL = re.compile(
    r"(?:(?:顾客|顧客|客人|这单|這單)\s*)?(?:cc|cancel(?:led|ed)?|取消(?:了)?|已取消|batal)[。.!！]*", _FLAGS)


# Direct confirmations posted by a human in the assigned worker's own group.
_WORK_SHIFT_END = re.compile(
    rf"(?:(?P<code>{_CODE})(?:[ \t]*[:：][ \t]*|[ \t]+|(?=放工)))?"
    r"(?:我?(?:已经|已)?放工了?|我(?:今天|今晚)?(?:现在|現在|已经|已經|已|先|要先)?(?:下班|收工)了?|"
    r"(?:หนู|ฉัน|ผม)\s*เลิกงานแล้ว(?:ค่ะ|คะ|ครับ)?|"
    r"i (?:am clocking out|have finished my shift)(?: for (?:today|the night))?|off)[。.!！]*", _FLAGS)
_SELF_OFF = re.compile(
    r"(?:(?:brother|bro|boss|sorry|today|just now|now)[,!. \t]+)*"
    r"(?:(?:i (?:have|got|feel|am)|my) [a-z][a-z ,.'\t-]{0,80}?[,. \t]+)?"
    r"(?:so[, \t]+)?i(?:['’]m| am)?[ \t]+off(?:[ \t]+(?:now|today|for today))?"
    r"(?:[ \t]+(?:na|ka|kha))*[ \t!！.。🙏🏻🏼🏽🏾🏿\ufe0f]*", _FLAGS)
_UNCERTAIN_OFF = re.compile(
    r"\b(?:not|never|no|if|when|whether|maybe|might|will|can|could|would|should|"
    r"tomorrow|later|yesterday|next|after|ask(?:ed)?|say(?:s)?|said|told|wonder(?:ing)?)\b"
    r"|n['’]t\b|[?？]", _FLAGS)
_WORK_OVERNIGHT_ONLY = re.compile(
    r"(?:(?:today[, ]+)?(?:i (?:can |will )?)?(?:(?:work|do|take) )?"
    r"(?:only (?:ovn|overnight)|(?:ovn|overnight) only)(?: today)?(?: (?:na )?kh?a)?"
    r"|(?:我)?(?:今天|今日|今晚)?(?:我)?只(?:做|接|做单|接單|接单)?(?:过夜|過夜|ovn)(?:单|單)?"
    r"|(?:วันนี้|คืนนี้)?(?:หนู|ฉัน)?(?:รับ|ทำงาน)(?:เฉพาะ|แค่)(?:งาน)?(?:ค้างคืน|ข้ามคืน|ovn)(?:เท่านั้น)?(?:นะคะ|ค่ะ|คะ)?)"
    r"[.!。！]*", _FLAGS)
# Standalone statements about this worker's availability. A booking time or a
# question about somebody else's availability must not change a worker's status.
_AM_PM_CLOCK = r"\d{1,2}(?:[.:]\d{2})?\s*[ap]m"
_ZH_CLOCK = (
    r"(?:凌晨|早上|上午|中午|下午|傍晚|晚上|今晚)\s*(?:\d{1,2}|[一二两兩三四五六七八九十]{1,3})"
    r"\s*[点點](?:半|\d{1,2}分?)?"
)
_RESUME_CLOCK = rf"(?P<clock>{_AM_PM_CLOCK}|\d{{1,2}}:\d{{2}}|{_ZH_CLOCK})"
_SHIFT_CLOCK = rf"(?P<clock>{_AM_PM_CLOCK}|\d{{1,2}}[.:]\d{{2}}|{_ZH_CLOCK})"
_SHIFT_EN_END = r"(?: today)?(?: mai ka[?？]?| (?:na )?kh?a)?"
_ROOM_OPENING = re.compile(
    rf"(?:(?P<day>today|tomorrow|tmr) )?(?:i )?work(?:s|ing)?"
    rf" (?:at |from )?{_SHIFT_CLOCK}(?: (?:na )?kh?a)?", _FLAGS)
_ROOM_COMPANY_START_TH = re.compile(
    r"(?:เจ้านาย\s*[,，]?\s*)?(?:วันนี้\s*)?(?:หนู|ฉัน)?\s*เริ่ม\s*"
    r"(?:ทำ\s*(?:งาน\s*)?|งาน\s*)ตาม\s*เวลา\s*บริษัท\s*"
    r"(?P<clock>\d{1,2}[.:]\d{2})\s*(?:นาฬิกา|น\.?)?\s*(?:นะคะ|ค่ะ|ครับ)?", _FLAGS)
_ROOM_DAY_OFF = re.compile(
    r"(?:วันนี้\s*(?:ฉัน|หนู|ผม)?\s*(?:ขอ)?หยุด(?:งาน)?(?:หนึ่งวัน|ทั้งวัน)?(?:นะคะ|ค่ะ|คะ|ครับ)?|"
    r"(?:我)?今天(?:我)?(?:想|要|请|請)?(?:休息一天|休假|请假一天|請假一天)|"
    r"(?:i(?:['’]d like to| want to| will) take (?:the|a) day off today|day off today|today off)"
    r"(?: (?:na )?kh?a)?)", _FLAGS)


# Match a complete opening report. Daypart words bind to the clock in the
# original sentence, so translating "petang" or "ng umaga" cannot flip AM/PM.
_ROOM_LOCAL_START = re.compile(
    r"(?:(?:hari ini\s+)?(?:saya|aku|sy)\s+(?:mula(?:kan)?\s+(?:kerja|syif)|masuk\s+(?:kerja|shift)|kerja)"
    r"(?:\s+hari ini)?(?:\s+(?:pukul|jam))?|(?:ang\s+)?(?:pasok|shift)\s+ko(?:\s+ngayon)?"
    r"(?:\s+(?:ay|sa|ng))*|(?:papasok|magsisimula)\s+(?:na\s+)?ako(?:\s+sa\s+trabaho)?(?:\s+(?:ng|sa))?)"
    r"\s+(?:alas[-\s]*)?(?P<h>\d{1,2}|[a-z]+(?: belas)?)(?:[.:](?P<m>\d{2}))?\s*"
    r"(?:(?:ng|sa)\s+)?(?P<period>am|pm|pagi|petang|malam|umaga|hapon|gabi)(?:\s+po)?", _FLAGS)
_DAYPART = {"pagi":"am","umaga":"am","petang":"pm","malam":"pm","hapon":"pm","gabi":"pm"}


_ROOM_HOUR_WORDS = {
    word: hour for words in (
        ("una", "dos", "tres", "kuwatro", "singko", "sais", "siyete", "otso", "nuebe", "diyes", "onse", "dose"),
        ("satu", "dua", "tiga", "empat", "lima", "enam", "tujuh", "lapan", "sembilan", "sepuluh", "sebelas", "dua belas"),
    ) for hour, word in enumerate(words, 1)
}


def _local_opening_clock(text, day):
    report = _ROOM_LOCAL_START.fullmatch(text)
    if not report:
        return None
    period = report["period"].lower()
    hour = _ROOM_HOUR_WORDS.get(report["h"].lower(), report["h"])
    meridiem = "am" if str(hour) == "12" and period in ("malam","gabi") else _DAYPART.get(period,period)
    return _resume_clock(f"{hour}:{report['m'] or '00'}{meridiem}", day)


# Remove only a greeting or sign-off around the report. Keep every substantive
# clause, including negations, tomorrow's date and references to another worker.
_ROOM_ADDRESS = re.compile(
    r"^(?:boss|老板|老闆|เจ้านาย|bos|sir|ma['’]?am)(?:\s*[,，:：]\s*|\s+)", re.I)
_ROOM_SIGNOFF = re.compile(
    r"(?:\s*[,，。.!！]\s*|\s+)(?:thanks?(?: you)?|thank you|谢谢|謝謝|salamat(?: po)?|terima kasih)"
    r"[.!。！🙏\s]*$", re.I)


def _room_report_body(text):
    return _ROOM_SIGNOFF.sub("", _ROOM_ADDRESS.sub("", text.strip())).strip()


def _reply_to_opening_question(message):
    question = message.get("reply_to_message")
    if not question:
        return False
    asks, target = _shift_question(question)
    sender = message["from"]["id"]
    return (asks and target in (0,sender) and _direct_worker_author(question)
            and question["from"]["id"] != sender and question.get("chat",{}).get("id")==message["chat"]["id"]
            and source_topic(question)==source_topic(message)
            and 0 < question.get("message_id",0) < message["message_id"]
            and 0 <= message["date"]-question.get("date",0) <= 1800
            and duty_day(datetime.fromtimestamp(question["date"],MYT))==duty_day(datetime.fromtimestamp(message["date"],MYT)))


def _room_shift_report(text, posted):
    value = _room_report_body(text).rstrip(".!。！")
    if "\n" in value or len(text) > 160:
        return None
    value = " ".join(value.split())
    local = datetime.fromtimestamp(posted, MYT)
    day = duty_day(local)
    after_job = re.fullmatch(rf"(?:(?:可以(?:接)?|能接)[，,、 ]*)?(?:接完|做完|结束|結束)(?:这|這)(?:一)?[单單][，,、 ]*{_SHIFT_CLOCK}\s*(?:才|再)?(?:开工|開工|上班|接单|接單)", value, _FLAGS)
    if after_job:
        clock = _resume_clock(after_job["clock"], day)
        return (day, int(clock.timestamp()), False) if clock else None
    if _ROOM_DAY_OFF.fullmatch(value):
        return day, int(datetime.combine(day + timedelta(days=1), time(3), MYT).timestamp()), True
    opening = _local_opening_clock(value, day)
    if opening is not None:
        return day, int(opening.timestamp()), False
    match = _ROOM_OPENING.fullmatch(value) or _ROOM_COMPANY_START_TH.fullmatch(value)
    if not match:
        return None
    if (match.groupdict().get("day") or "").lower() in {"tomorrow", "tmr"}:
        day += timedelta(days=1)
    clock = _resume_clock(match["clock"], day)
    if clock is None:
        return None
    return day, int(clock.timestamp()), False


_RESUME_EN = re.compile(
    rf"(?:today[, ]+)?(?:(?:i (?:can |will )?|can )?(?:start work(?:ing)?|resume work)(?: again)?|"
    rf"(?:i(?:['’]m| am) )?(?:available|ready|back)|(?:my )?(?:work )?start time (?:is|changed to)|"
    rf"i(?: will|['’]ll)? (?:come in to work|start my shift|arrive at work))"
    rf" (?:at |from )?{_SHIFT_CLOCK}{_SHIFT_EN_END}", _FLAGS)
_RESUME_EN_AFTER = re.compile(
    rf"(?:today[, ]+)?{_SHIFT_CLOCK} (?:start work(?:ing)?|resume work){_SHIFT_EN_END}", _FLAGS)
_RESUME_TH = re.compile(
    r"(?:วันนี้)?\s*(?:หนู|ฉัน)?\s*(?:ขอ|ขิ)?\s*(?:เริ่มงาน|เริ่มทำงาน|เข้างาน|กลับมาเริ่มงาน)"
    r"\s*(?:ตามเวลา|อีกครั้ง)?\s*(?:นะคะ|ค่ะ|คะ)?\s*(?:ตอน|เวลา)?\s*"
    r"(?P<clock>\d{1,2}(?:[.:](?:\d{2}|oo))?(?:\s*[ap]m)?)\s*(?:นาฬิกา|น\.?)?\s*(?:นะคะ|นะคั|ค่ะ|คะ|ได้ไหมคะ(?:\s+ท้องเสีย)?)?", _FLAGS)
_RESUME_VERB = r"(?:开工|開工|上班|到岗|到崗|接单|接單|有空)"
_RESUME_ZH_AFTER = re.compile(
    rf"(?:今天|今日)?我?(?:今天|今日)?(?:要到|等到|改到|改成)?{_SHIFT_CLOCK}\s*(?:才|再)?(?:开始|開始|能|可以|恢复|恢復)?{_RESUME_VERB}", _FLAGS)
_RESUME_ZH_BEFORE = re.compile(
    rf"(?:今天|今日)?我?(?:今天|今日)?(?:可以|恢复|恢復)?{_RESUME_VERB}(?:时间|時間)?(?:改到|改成|改为|改為|是|从|從)?\s*{_SHIFT_CLOCK}", _FLAGS)
_RETURN_QUESTION = re.compile(r"(\d{1,2}(?:[.:]?\d{2})?\s*[ap]m)\s+come back\s*[?？]", _FLAGS)
_RESUME_SHORT = re.compile(
    rf"(?:(?:改到|改成|改为|改為)\s*|(?:changed?|chg|moved?) (?:to )?)?{_SHIFT_CLOCK}{_SHIFT_EN_END}", _FLAGS)
_SHIFT_QUESTION = re.compile(
    r"(?:what time (?:do you |will you |can you |you )?(?:start work(?:ing)?|resume work)|"
    r"(?:what is (?:your )?)?(?:work start time|start work time)|"
    r"(?:你|妳)?(?:今天)?(?:几点|幾點)(?:开工|開工|上班)|"
    r"(?:วันนี้)?(?:เริ่มงาน|เข้างาน)กี่โมง(?:คะ|ค่ะ)?)\s*[?？]?", _FLAGS)
_SHIFT_REPLY_CLOCK = re.compile(rf"{_SHIFT_CLOCK}{_SHIFT_EN_END}", _FLAGS)


# The room translator can use several English constructions for the same
# first-person statement. Third-person times, questions and bookings do not match.
_TRANSLATED_SHIFT = re.compile(
    rf"(?:(?:today[, ]+)?(?:my (?:shift|workday|work|working hours?) (?:starts?|begins?|is)|"
    rf"i(?:['’]ll| will)? (?:start(?: my shift| working| work)|begin (?:work|my shift)|"
    rf"(?:clock|come) in(?: for work)?|go (?:in )?to work)|i(?:['’]m| am) (?:starting work|clocking in))"
    rf"\s+(?:at |from )?){_SHIFT_CLOCK}(?: today)?[.!]?", _FLAGS)
_TRANSLATED_SHIFT_INTENT = re.compile(r"\b(?:my (?:shift|workday) (?:starts?|begins?)|my start time|"
    r"i (?:usually )?(?:start|begin|resume) work|clock(?:ing)? in|start(?:ing)? (?:my shift|work))\b", re.I)


def _answers_shift_question(message, original, text):
    if not _SHIFT_REPLY_CLOCK.fullmatch(text.strip().rstrip(".!。！")):
        return False
    posted = original.get("date")
    return (original.get("chat", {}).get("id") == message["chat"]["id"]
            and (source_topic(original) or 1) == (source_topic(message) or 1)
            and type(posted) is int and 0 < posted <= message["date"]
            and duty_day(datetime.fromtimestamp(posted, MYT)) == duty_day(datetime.fromtimestamp(message["date"], MYT))
            and _direct_worker_author(original)
            and bool(_SHIFT_QUESTION.fullmatch((original.get("text") or "").strip())))


# A clock in a room is only an answer when the conversation establishes its purpose.
_CONTEXT_TIME = re.compile(r"(?<![0-9])(?P<h>2[0-3]|1[0-9]|0?[0-9])(?:[.:](?P<m>[0-5][0-9]))?\s*(?P<p>am|pm)?(?![0-9])", re.I)
_CONTEXT_QUESTION = re.compile(r"(?:start work time|work start time|what time (?:start work|you start)|"
    r"几点上班|幾點上班|几点开工|幾點開工|anong oras (?:ang (?:pasok|shift) mo|ka papasok)|pukul berapa (?:mula|masuk) kerja|"
    r"(?:mula|masuk) kerja pukul berapa|mấy giờ (?:đi|bắt đầu) làm)\s*[?？]?", re.I)
_CONTEXT_YES = re.compile(r"(?:yes|yeah|correct|ok(?:ay)?(?: ka)?|是的?|对的?|對|没错|是|oo(?: po)?|opo|tama(?: po)?|ya|betul|ใช่(?:ค่ะ|คะ)?|ค่ะ|đúng(?: rồi)?)\s*[.!。！]?", re.I)
_CONTEXT_NO = re.compile(r"(?:no(?: ka)?|不是|不对|不對|ไม่ใช่(?:ค่ะ)?|bukan|tidak|hindi(?: po)?|không)\s*[.!。！]?", re.I)
_SHIFT_TRANSLATION_HINT = re.compile(r"trễ|bận|đến muộn|quay lại|retard|reviens|empiezo|vuelvo|sampai|balik|"
                                    r"\b(?:pasok|papasok|magsisimula|trabaho|alas|kerja|syif|pukul)\b|到岗|到崗|返工|上工|มาช้า|มาสาย|กลับมา|赶不及|趕不及|晚点到|晚點到|晚一点到|晚一點到", re.I)
_SHIFT_INTENT = re.compile(r"开工|開工|上班|才[来來到]|เริ่มงาน|เข้างาน|มาทำงาน|mula kerja|masuk kerja|"
                           r"bắt đầu làm|đi làm|\b(?:my shift|start work|come in|clock in)\b", re.I)
# An explicit original opening statement and a clock warrant clarification
# even if the translation paraphrases away the work verb.
_WRITTEN_OPENING = re.compile(
    r"(?:开工|開工|上班|到岗|到崗|返工|เริ่ม\s*(?:ทำ\s*)?งาน|เข้างาน)|"
    r"\b(?:pasok ko|papasok ako|(?:mula|masuk)\s+kerja|my shift (?:starts?|begins?))\b", re.I)
_NON_SHIFT_TIME = re.compile(r"[?？/@=#\n]|\b(?:customer|booking|cash|rm|shot|mirror|cancel|if|maybe|not|tomorrow)\b|"
                             r"\b(?:client|guest|appointment|paid|payment|yesterday|bukas|kahapon|baka|kung|hindi|mungkin|kalau|semalam|bukan|tidak)\b|客[人户戶]|预[约訂]|預約|如果|可能|不是|明天|她|他|你|ลูกค้า|พรุ่งนี้|pelanggan|esok", re.I)


def _shift_question(message):
    text = (message.get("text") or "").strip()
    targets = []
    # Telegram offsets are UTF-16. Remove only actual leading addressees.
    for entity in message.get("entities") or ():
        if entity.get("type") not in ("mention","text_mention") or entity.get("offset") != 0:
            continue
        targets.append((entity.get("user") or {}).get("id") or 0)
        text = text.encode("utf-16-le")[2*entity["length"]:].decode("utf-16-le").lstrip(" ,，:：")
        break
    return bool(_SHIFT_QUESTION.fullmatch(text) or _CONTEXT_QUESTION.fullmatch(text)), next(iter(targets),0)


def _answer_clock(text, day):
    value = unicodedata.normalize("NFKC",text).strip().casefold()
    value = "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in value)
    if len(value)>80 or _NON_SHIFT_TIME.search(value):
        return None
    # Keep meridiem ambiguous until the worker confirms it or has confirmed this convention.
    value = re.sub(r"([一二两兩三四五六七八九十]{1,3})(?=[点點])",
                   lambda m: str(int(_meal_number(m[1]))) if _meal_number(m[1]) else m[1], value)
    value = re.sub(r"\b(12(?:[.:]\d{2})?)\s*(?:(?:ng|sa)\s+)?(?:malam|gabi)\b", r"\1am", value)
    value = re.sub(r"(?<=\d)\s*(?:(?:ng|sa)\s+)?(pagi|umaga|petang|malam|hapon|gabi)\b",
                   lambda m: _DAYPART[m[1]], value)
    matches = list(_CONTEXT_TIME.finditer(value))
    if len(matches)!=1:
        return None
    found, = matches
    h, minute, period = int(found["h"]), int(found["m"] or 0), found["p"]
    if period and not 1 <= h <= 12:
        return None
    template = " ".join((value[:found.start()]+"{clock}"+value[found.end():]).split())
    bare = re.fullmatch(r"(?:at |pukul |jam |ตอน|เวลา)?\{clock\}(?:\s*(?:点|點|โมง|ค่ะ|คะ|นะคะ|นะ|ka|na|lah|ya))?[.!。！]?",template)
    choices = [h%12+12*(period=="pm")] if period else ([h%12,h%12+12] if 1<=h<=12 else [h])
    options = [datetime.combine(day+timedelta(days=v<=3),time(v,minute),MYT) for v in choices
               if v>=11 or v<3 or (v==3 and not minute)]
    if not options:
        return None
    native_period = re.search(_ZH_CLOCK, value)
    if native_period:
        resolved = _resume_clock(native_period[0], day)
        if resolved not in options:
            return None
        return template, bool(bare), h, [resolved], False
    options.sort(key=lambda t:t.timestamp())
    # Unqualified clock answers are never assigned a different meridiem silently.
    ambiguous = len(options)>1 or (not period and found["m"] is None and 1<=h<=12)
    return template, bool(bare), h, options, ambiguous


def _confirm_shift_text(proposed):
    if proposed is None:
        return "What time do you start work? Please include AM or PM."
    return f"Do you start work at {proposed}? If your start time is different, reply with the time and include AM or PM."


def _resume_clock(text, day):
    try:
        clock = _hotel_clock(text, day)
    except MorningFormatError:
        match = re.fullmatch(
            r"(凌晨|早上|上午|中午|下午|傍晚|晚上|今晚)\s*([0-9一二两兩三四五六七八九十]{1,3})\s*[点點](半|\d{1,2}分?)?", text)
        if not match:
            return None
        period, number, minute = match.groups()
        digits = "零一二三四五六七八九"
        number = number.replace("两", "二").replace("兩", "二")
        if number.isascii():
            hour = int(number)
        elif len(number) == 1 and number in digits[1:]:
            hour = digits.index(number)
        elif number in ("十", "十一", "十二"):
            hour = {"十": 10, "十一": 11, "十二": 12}[number]
        else:
            return None
        minute = 30 if minute == "半" else int((minute or "0").rstrip("分"))
        if not 1 <= hour <= 12 or minute > 59:
            return None
        if period in ("晚上", "今晚") and (hour == 12 or hour <= 3):
            hour %= 12
        elif period in ("下午", "傍晚", "晚上", "今晚") or (period == "中午" and hour <= 2):
            hour = hour % 12 + 12
        elif period in ("凌晨", "上午", "早上"):
            hour %= 12
        clock = datetime.combine(day, time(hour, minute), MYT)
    if clock.hour < 3 or clock.time() == time(3):
        return clock + timedelta(days=1)
    return clock if clock.hour >= 11 else None


_MEAL_ACTIVITY = (
    r"(?:(?:now )?(?:(?:i(?: am|'m|'ll| will)?|i'm) )?(?:go(?:ing)? (?:out )?(?:to )?(?:eat|have (?:lunch|dinner))|"
    r"go(?:ing)? for (?:lunch|dinner)|(?:take|taking|on) (?:a )?(?:meal|lunch|dinner) break|"
    r"(?:having|eating) (?:lunch|dinner)|(?:lunch|meal|dinner) break)"
    r"(?: (?:at )?r(?:n|&)f)?(?: (?:na )?ka)?(?: for)?|"
    r"(?:หนู|ฉัน)?\s*(?:ขอ)?(?:ไป)?(?:กินข้าว|ทานข้าว)(?:ก่อน)?(?:นะคะ|ค่ะ)?|"
    r"(?:我)?(?:现在|現在)?(?:先)?(?:要)?(?:去)?(?:吃[饭飯]|用餐|休息)|"
    r"(?:(?:saya|aku|sy|sya|nak|mau)\s+)*(?:pergi\s+|gi\s+)?(?:rehat(?:\s+makan)?|makan(?:\s+dulu)?)"
    r"(?:\s+(?:sekarang|selama))?)")
_MEAL_BREAK = re.compile(_MEAL_ACTIVITY + r"[ ,，]*(?P<length>[0-9]{1,3}(?:\.5)?|half|an?|one|two|"
                         r"satu|dua|setengah|半|[一二三四五六七八九十两兩]{1,3})\s*(?:个|個)?\s*"
                         r"(?P<unit>hours?|hrs?|h|jam|ชั่วโมง|ชม\.?|小时|小時|钟头|鐘頭|minutes?|mins?|minit|menit|นาที|分钟|分鐘)"
                         r"(?:后回来|後回來|后回來|后回|後回|后继续|後繼續)?(?:\s*(?:na ka|ka|นะคะ|ค่ะ|先|啊))?", _FLAGS)
_MEAL_NOTICE = re.compile(_MEAL_ACTIVITY, _FLAGS)
_DURATION_CLUE = re.compile(r"(?<!\d)\d{1,2}(?!\d)|分[钟鐘]|小[时時]|ชั่วโมง|นาที|"
                            r"\b(?:jam|minit|menit|hours?|minutes?|heures?|horas?|minutos?|giờ|phút|"
                            r"stunden?|minuten|heure|ora|minuti|час\w*|минут\w*|ăn|makan|déjeuner|almorzar|manger)\b|時間|시간|분|吃饭|吃飯|กินข้าว|ご飯|食事|ຊົ່ວໂມງ|ນາທີ", re.I)


def _meal_text(text):
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().replace("’", "'").split()).rstrip(".!。！")
    text = re.sub(r"([一二两兩三四五六七八九1-9])个?半(?=小[时時]|[钟鐘][头頭])",
                  lambda m: str(_meal_number(m[1]) + Decimal(".5")), text.replace("個", "个"))
    text = re.sub(r"\bsejam\b", "1 jam", text)
    text = re.sub(r"\bhalf (?:an? )?hour\b", "0.5 hour", text)
    prefixed = re.fullmatch(r"(?:i(?: am|'m) )?taking (?:a |an )?([\d.]+|one|two)[ -](hour|minute)"
                            r" (lunch|dinner|meal) break", text)
    if prefixed:
        return f"{prefixed[3]} break {prefixed[1]} {prefixed[2]}"
    return text


def _meal_number(text):
    words = {"half": ".5", "半": ".5", "setengah": ".5", "a": "1", "an": "1", "one": "1",
             "two": "2", "satu": "1", "dua": "2"}
    if text in words:
        return Decimal(words[text])
    if re.fullmatch(r"[一二三四五六七八九十两兩]+", text):
        digits = "零一二三四五六七八九"
        text = text.replace("两", "二").replace("兩", "二")
        if len(text) == 1 and text != "十":
            return digits.index(text)
        ten = re.fullmatch(r"([一二三四五六七八九]?)十([一二三四五六七八九]?)", text)
        if not ten:
            return 0
        return (digits.index(ten[1]) if ten[1] else 1) * 10 + (digits.index(ten[2]) if ten[2] else 0)
    return Decimal(text)


def _meal_end(text, posted):
    meal = _MEAL_BREAK.fullmatch(_meal_text(text))
    if not meal:
        return None
    minutes = Decimal(_meal_number(meal["length"]))
    if meal["unit"].lower().startswith("h") or meal["unit"] in {"jam","ชั่วโมง","ชม","ชม.","小时","小時","钟头","鐘頭"}:
        minutes *= 60
    if minutes != minutes.to_integral_value() or not 0 < minutes <= 1440:
        return None
    closing = datetime.combine(duty_day(datetime.fromtimestamp(posted, MYT)) + timedelta(days=1), time(3), MYT)
    return min(posted // 60 * 60 + int(minutes) * 60, int(closing.timestamp()))


def parse_work_resume(text, posted):
    text = _room_report_body(text)
    if "\n" in text or len(text) > 100:
        return None
    text = " ".join(text.strip().rstrip(".!。！").split())
    until = _meal_end(text, posted)
    if until is not None:
        return until, False
    # Accept a label separator before the clock, preserving punctuation within the time.
    text = re.sub(r"(?<=[^\d\s])\s*[.:,：，。．]\s*(?=\d)", " ", text)
    for pattern in (_RESUME_EN, _RESUME_EN_AFTER, _RESUME_TH, _RESUME_ZH_BEFORE, _RESUME_ZH_AFTER, _RESUME_SHORT):
        match = pattern.fullmatch(text)
        if match:
            clock_text = match["clock"]
            if pattern is _RESUME_TH:
                clock_text = re.sub(r"(?<=[.:])oo", "00", clock_text, flags=re.I)
            clock = _resume_clock(clock_text, duty_day(datetime.fromtimestamp(posted, MYT)))
            if clock is not None:
                return int(clock.timestamp()), pattern is _RESUME_SHORT
    return None


# Only direct status statements can start a pause. A reason from a customer,
# a conditional, or a question is not evidence that the worker is unavailable.
_DELAY_REASON = re.compile(
    r"(?:(?:我)?(?:今天|现在|現在)?(?:突然)?(?:晚(?:一[点點]|[点點])到|生病了?|病了|身体不舒服|身體不舒服|不舒服|肚子痛|发烧了?|發燒了?|要去看医生|要去看醫生|有事(?:情)?|有急事|"
    r"堵车了?|堵車了?|塞车了?|塞車了?|车坏了|車壞了|要迟到|會遲到|会迟到|迟点开工|遲點開工|要晚点开工|要晚點開工|晚点上班|晚點上班|要迟点开工|要遲點開工)"
    r"(?:了)?(?:[，, ]*(?:需要|想|要|得|先)?(?:休息(?:一下)?|晚[点點]开工|晚[点點]開工|推迟开工|推遲開工|迟点上班|遲點上班|晚点上班|晚點上班))?|"
    r"(?:i(?:'m| am| feel) (?:sick|ill|unwell|not feeling well|running late|going to be late|stuck in traffic)|"
    r"i (?:have something to do|have an emergency|have a fever|have a headache|need to rest|will (?:be late|start late))|"
    r"something (?:has )?come up|something came up|stuck in traffic|running late|i(?: will|\x27ll) (?:arrive|come in) (?:a (?:little|bit) )?late)"
    r"(?:[, ]+(?:i )?(?:need to |have to |will )?rest)?|"
    r"(?:(?:saya|aku|sy) )?(?:sakit|kurang sihat|ada (?:hal|urusan|kecemasan)|lambat masuk kerja|tersangkut dalam kesesakan)"
    r"(?:[, ]+(?:nak |perlu )?rehat)?|(?:หนู|ฉัน)?(?:ไม่สบาย|ป่วย|ติดธุระ|รถติด|มาทำงานสาย)(?:ค่ะ|คะ)?"
    r"(?:\s*(?:ขอ)?พัก(?:ก่อน)?(?:ค่ะ)?)?)", re.I)
_FOOD_ERRAND = re.compile(
    r"(?:(?:now )?i(?: am|'m)? (?:go(?:ing)?(?: out)?(?: to)?|went to) (?:buy|get|pick up) (?:some )?food(?: (?:na )?kh?a)?|"
    r"(?:我)?(?:先)?(?:出去|去)買[飯餐]|(?:我)?(?:先)?(?:出去|去)买[饭餐])"
    r"(?:[,， ]+(?:(?:when )?(?:i )?(?:come|get) back[ ,]+i(?:'ll| will)? (?:tell|let) you(?: know)?|"
    r"(?:i(?:'ll| will) (?:tell|let) you(?: know)? when i (?:come|get) back)|[回返][來来]再(?:通知|跟你[说說])))?(?: (?:na )?kh?a)?", re.I)
_DELAY_HINT = re.compile(r"sick|unwell|late|delay|rest|urgent|emergency|traffic|sakit|sihat|urusan|"
                         r"生病|有事|迟|遲|休息|不舒服|堵车|塞車|ป่วย|ไม่สบาย|ธุระ|รถติด|病|malade|retard|"
                         r"bệnh|ốm|bận|enfermo|enferma|sakit|ປ່ວຍ", re.I)
_BACK_NOW = re.compile(r"(?:我)?(?:回来了|回來了|到了可以开工|现在可以开工|現在可以開工)|"
                       r"(?:i(?:'m| am) )?(?:back(?: now| already)?|ready (?:now|to work))(?: (?:na )?ka)?|"
                       r"(?:i (?:am |have )?)?(?:just |already )?(?:come|came) back(?: already| now)?(?: (?:na )?ka)?|"
                       r"(?:saya )?(?:dah|sudah) (?:balik|sampai)|กลับมาแล้ว(?:ค่ะ)?", re.I)


def _delay_answer(text, posted, original):
    value = _meal_text(text).strip(" ,，")
    if _BACK_NOW.fullmatch(value):
        return posted // 60 * 60
    additional = re.match(r"^(?:再|还要|還要|another\s+|อีก\s*|lagi )", value)
    if additional:
        value = value[additional.end():]
    duration = re.sub(r"(?:[后後](?:再)?(?:开工|開工|上班|回来|回來))$", "", value)
    until = _meal_end("meal break " + duration, posted if additional else original)
    if until is not None:
        return until
    value = re.sub(r"^(?:我)?(?:会在|會在|要到|大概|到达|到)|^(?:(?:i(?: will|\x27ll) )?(?:be back|start work) (?:at )?|until |at |pukul |jam |เวลา\s*)", "", value)
    value = re.sub(r"\s*(?:才?[回返]来|才?[回返]來|开工|開工|上班|回来上班|回來上班|start work)$", "", value)
    resume = parse_work_resume(value.strip(), posted)
    if resume and resume[0] >= posted // 60 * 60:
        return resume[0]
    return None


def _delay_notice(text):
    value = _meal_text(text)
    if not re.search(r"如果|可能|不是|不会|不會|客人|客户|顧客|她|他|你|妳|明天|明日|[?？]", value):
        delayed = re.fullmatch(r"(?:[^,，。!?？]{1,40}[,，]\s*)?(?:我(?:今天)?)?(?:要|会|會|得)?"
                               r"(?:晚一?[点點]|[迟遲]一?[点點]|推[迟遲])(?:才)?(?:开工|開工|上班|开始工作|開始工作)", value)
        if delayed:
            return True, ""
    if _MEAL_NOTICE.fullmatch(value) or _FOOD_ERRAND.fullmatch(value):
        return True, ""
    reason = _DELAY_REASON.match(value)
    if reason:
        tail = value[reason.end():].strip(" ,，")
        # Reject trailing chat unless it is a concrete scheduling expression.
        if not tail or _DELAY_TIME_TAIL.match(tail):
            return True, tail
    return False, ""


_DELAY_TIME_TAIL = re.compile(r"^(?:[0-9半一二两兩三四五六七八九十]|(?:下午|晚上|今晚|早上|明早|到|再)|"
                              r"(?:for|until|at|another|one|two|half|an?|pukul|satu|setengah|i\x27ll|i will|be back|start work)\b)", re.I)


DELAY_QUESTION = "When can you start work? Reply with a time (e.g. 8pm) or how long you need from your first message (e.g. 30 min)."


def _dispatch_question(hours, venue, base):
    if not hours:
        return "How many hours is this outcall? Please reply with the duration, e.g. 8h."
    if not venue:
        return "What is the destination for this outcall?"
    if base is None:
        return "What are the booking amount and the car fare? Reply with both amounts, e.g. 780+120."
    return ""


def _early_question(code, start):
    clock = _slot_time(start, duty_day(start)).replace(".", ":")
    return f"{code} · Can you start early for the {clock} booking?"


_WORK_EXTEND = re.compile(
    rf"(?:customer[ \t]+)?extend[ \t]+{_DURATION}(?:[ \t]*[1-9]\d?[ \t]*s)?"
    r"(?:[ \t]+(?:rm[ \t]*)?(?P<amount>\d{1,9}(?:\.\d{1,2})?))?", _FLAGS)
_WORK_CHECK_IN = re.compile(r"in(?:[ \t]*\d{1,3}(?:(?:[./]|[ \t]+)\d{1,4})?)?", _FLAGS)
_ROOM_REQUEST = re.compile(rf"(?P<code>{_CODE})\s+房[号號]\s+(?:rm\s*)?(?P<amount>[1-9]\d{{0,5}})", _FLAGS)
_JOB_NUMBER = r"(?P<job>[1-9]\d?(?:\.\d{1,2}){0,12})"
_NUMBERED_IN = re.compile(rf"in\s*{_JOB_NUMBER}(?:(?:/|\s+)(?:rm\s*)?(?P<amount>[1-9]\d{{0,5}}))?", _FLAGS)
_NUMBERED_OUT = re.compile(rf"out\s*{_JOB_NUMBER}(?:(?:/|\s+)(?:rm\s*)?(?P<amount>[1-9]\d{{0,5}}))?", _FLAGS)
_MIRROR_OVN = re.compile(r"(?P<code>[1-9]\d{2}|MM)\s+mirror\s+(?:ovn|overnight)\s+"
    r"(?P<hours>[1-9]\d?)\s*(?:h|hrs?|hours?)\s+rm\s*(?P<price>[1-9]\d{0,5})", _FLAGS)
_MIRROR_CHANGE = re.compile(r"change(?:\s+to)?\s+([1-9]\d?)\s*(?:h|hrs?|hours?)(?:\s+(?:ka|kha|na))?[.!]?", _FLAGS)
_MIRROR_HEADER = re.compile(
    r"mirror[ \t]+now[ \t]+(?:rm[ \t]*)?([1-9]\d{0,5})[ \t]+"
    r"([1-9]\d?)[ \t]*(?:h|hr|hrs|hour|hours)(?:[ \t]*[1-9]\d?[ \t]*s)?", _FLAGS)
_MIRROR_ARRIVAL = re.compile(
    r"(?:客人|顾客|顧客)\s*(?:已(?:经|經)?\s*)?到(?:了)?\s*(?:mirror|照镜|照鏡)"
    r"(?:[ \t]*(?:rm[ \t]*)?(?P<price>[1-9]\d{0,5}))?(?:[ \t]*room)?[.!。！]?", _FLAGS)
_ARRIVAL_CUE = re.compile(
    r"(?:(?:customer|ctm|guest)[ \t]+)?(?:r|reach(?:ed)?|arrived|(?:dah[ \t]+|sudah[ \t]+)?sampai|room(?:[ \t]+lai)?)"
    r"(?:[ \t]+(?:bro|boss))?|(?:客人|顾客|顧客)?(?:已经|已經|已)?到(?:了|啦)", _FLAGS)
_ROOM_ARRIVAL_CARD = re.compile(
    r"(?:(?:[A-Z][A-Z0-9_-]{0,25})\s+)?(?P<code>[1-9]\d{2}|MM)\s+rm\s*(?P<price>[1-9]\d{1,4})"
    r"\s+[1-9]\d?\s*(?:s|shots?)\s+(?P<cue>[^\n]+)", _FLAGS)


def _room_arrival_cue(message):
    """Read the whole arrival phrase, excluding Telegram's addressed recipient."""
    body = message.get("text") or message.get("caption") or ""
    if not body or len(body) > 350:
        return None
    entities = message.get("entities" if message.get("text") else "caption_entities") or []
    raw = body.encode("utf-16-le")
    for entity in sorted(entities, key=itemgetter("offset"), reverse=True):
        if entity.get("type") in ("mention", "text_mention"):
            start = 2 * entity["offset"]
            raw = raw[:start] + raw[start + 2 * entity["length"]:]
    body = raw.decode("utf-16-le").strip().rstrip(".!。！").strip()
    card = _ROOM_ARRIVAL_CARD.fullmatch(body)
    cue = card["cue"] if card else body
    # Some clients send plain @handles without Telegram entities.
    cue = re.sub(r"[ \t]+@[a-zA-Z0-9_]+$", "", cue).strip()
    if _ARRIVAL_CUE.fullmatch(cue):
        return (card["code"].upper(), card["price"]) if card else (None, "")
    return None


_MIRROR_ARRIVAL_WAIT = re.compile(
    r"(?:wait(?:ing)?|still waiting|(?:客人|顾客|顧客)?(?:还在等|還在等|继续等|繼續等|等一下))[.!。！]?", _FLAGS)
_MIRROR_SHORT = re.compile(r"(?:(rm)[ \t]*)?([1-9]\d{1,5})[ \t]+[1-9]\d?[ \t]*s[ \t]+mirror(?:[ \t]+r)?", _FLAGS)
_LOCAL_MIRROR_PRICES = re.compile(r"(?P<code>[1-9]\d{2}|MM)\s*(?:看看|照镜|照鏡)\s*"
                                  r"(?:rm\s*)?[1-9]\d{1,3}\s*/\s*[1-9]\d{1,3}", _FLAGS)
_MIRROR_PRICE_PAIR = re.compile(
    r"(?:(?:bro|boss)\s+)?(?:(?:ctm|customer)\s+)?mirror\s+now\s+"
    r"(?:rm\s*)?[1-9]\d{1,3}\s*/\s*(?:rm\s*)?[1-9]\d{1,3}", _FLAGS)
_MIRROR_CODE_LIST = re.compile(
    r"(?P<codes>[1-9]\d{2}(?:-[1-9]\d{2})+)\s+[1-9]\d?\s*shots?\s+rm\s*(?P<price>[1-9]\d{1,3})"
    r"\s*(?:照镜|照鏡)\s*now", _FLAGS)
_MIRROR_QUESTION = re.compile(r"(?:saw (?:the )?customer|(?:did you )?see (?:the )?customer)\s*[?？]", _FLAGS)
_MIRROR_NO = re.compile(r"no(?:[ \t]+(?:ka|kha|na))?[.!]?", _FLAGS)
_MIRROR_DECLINE = re.compile(r"no[ \t]+(?:see|sse)(?:[ \t]+customer)?(?:[ \t]+(?:na|ka|kha))*[.!]?", _FLAGS)
_MIRROR_RETURN = re.compile(r"(?:ลูกค้ากลับมา(?:แล้ว)?(?:ค่ะ|คะ)?|(?:the[ \t]+)?customer[ \t]+"
                            r"(?:returned|came back|is back)|(?:顾客|顧客|客人)回[来來]了)[.!。！]?", _FLAGS)


def _mirror_payment_reply(reply, username, worker):
    """Trust the author and the purpose of this local reply, never its bank details as an order."""
    if not reply or any(k.startswith("forward_") for k in reply) or any(
            reply.get(k) for k in ("is_automatic_forward","sender_chat","via_bot","external_reply","sender_business_bot")):
        return False
    author = reply.get("from") or {}
    text = (reply.get("text") or "").strip()
    if author.get("id") == worker and _direct_worker_author(reply):
        return bool(re.fullmatch(r"bank(?:[ \t]+(?:ka|kha|please))?[.!]?", text, _FLAGS))
    if not (author.get("is_bot") and (author.get("username") or "").casefold() == username.casefold()):
        return False
    return bool(re.search(r"\bbank\b|แบงค์|ธนาคาร|银行|銀行",text,_FLAGS) and
                re.search(r"\b(?:giro|account|transfer|duitnow)\b|บัญชี|โอน|轉帳|转账|户口|戶口",text,_FLAGS))


def _mirror_offer(message, text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    package = re.fullmatch(r"(?:rm\s*)?([1-9]\d{1,4})\s+([1-9]\d?)h[1-9]\d?s\s+mirror(?:\s+r)?", lines[0], _FLAGS) if len(lines)==1 else None
    compact = _MIRROR_SHORT.fullmatch(lines[0]) if len(lines) == 1 else None
    local_prices = _LOCAL_MIRROR_PRICES.fullmatch(lines[0]) if len(lines) == 1 else None
    pair = _MIRROR_PRICE_PAIR.fullmatch(" ".join(lines))
    listed = _MIRROR_CODE_LIST.fullmatch(" ".join(lines))
    arrival = len(lines) == 1 and _MIRROR_ARRIVAL.fullmatch(lines[0])
    overnight = _MIRROR_OVN.fullmatch(text)
    if overnight:
        if int(overnight["hours"]) > 24:
            return None
        codes, minutes, amount = [overnight["code"].upper()], int(overnight["hours"])*60, overnight["price"]
    elif pair or arrival:
        codes, minutes, amount = None, 60, (arrival["price"] or "") if arrival else ""
    elif package:
        if int(package[2]) > 24:
            return None
        codes, minutes, amount = None, int(package[2])*60, package[1]
    elif listed:
        codes, minutes, amount = listed["codes"].split("-"), 60, listed["price"]
    elif local_prices:
        codes, minutes, amount = [local_prices["code"].upper()], 60, ""
    elif compact:
        codes, minutes, amount = None, 60, compact[2]
    else:
        header = _MIRROR_HEADER.fullmatch(lines[0])
        codes = [line.upper() for line in lines[1:]]
        if (not header or not codes or len(set(codes)) != len(codes)
                or not all(valid_code(code) for code in codes) or int(header[2]) > 24):
            return None
        minutes, amount = int(header[2])*60, header[1]
    # Native user forwards identify the sender and original timestamp, not the source mid.
    # Exclude channels, hidden authors, bot resends and quotes from this narrow offer format.
    direct = {k: v for k, v in message.items() if not k.startswith("forward_")}
    if not _direct_worker_author(direct):
        return None
    posted = message.get("date")
    if type(posted) is not int or posted <= 0:
        return None
    origin = message.get("forward_origin")
    if origin:
        if origin.get("type") != "user":
            return None
        sender, sent = origin.get("sender_user") or {}, origin.get("date")
    elif any(k.startswith("forward_") for k in message):
        sender, sent = message.get("forward_from") or {}, message.get("forward_date")
    else:
        sender, sent = message["from"], posted
    if (not isinstance(sender.get("id"), int) or sender["id"] <= 0 or sender.get("is_bot")
            or type(sent) is not int or not 0 < sent <= posted
            or duty_day(datetime.fromtimestamp(sent, MYT)) != duty_day(datetime.fromtimestamp(posted, MYT))):
        return None
    short = overnight or package or compact or local_prices or pair or arrival
    label = "short:" + " ".join(text.lower().split()) if short else "/".join(sorted(codes))
    # Keep the identity used by older workers for forwards and duplicate updates.
    identity_price = "" if arrival or (compact and not compact[1]) else amount
    key = f"{sender['id']}:{sent}:{minutes}:{identity_price}:" + label
    if short and not origin and not any(k.startswith("forward_") for k in message):
        key += f":{message['chat']['id']}:{message['message_id']}"
    return codes, minutes, amount, key, bool(arrival)
_WORK_PACKAGE_CHANGE = re.compile(
    rf"(?P<worker>[\w@'-]{{1,40}})[ \t]+change[ \t]+{_DURATION}[ \t]*[1-9]\d?[ \t]*s"
    r"[ \t]+\([ \t]*rm[ \t]*(?P<amount>[1-9]\d{0,5})[ \t]*\)", re.IGNORECASE)


def _local_package_worker(message, label, code):
    # A native text mention identifies who may start this package. Verify the
    # visible name against the group's bound number and title even for mentions.
    title = message["chat"].get("title", "")
    if label.upper() != code and not re.search(
            rf"(?<![a-zA-Z0-9]){re.escape(code)}\s*[-–—]\s*{re.escape(label)}(?!\w)", title, re.IGNORECASE):
        return False, None
    for entity in message.get("entities", []):
        if entity.get("offset") == 0 and entity.get("type") == "text_mention":
            user = entity.get("user") or {}
            if (entity.get("length") != len(label.encode("utf-16-le")) // 2 or user.get("is_bot")
                    or type(user.get("id")) is not int or user["id"] <= 0):
                return False, None
            return True, user["id"]
    return True, None
_OUTCALL_NOTE = re.compile(
    rf"(?P<code>{_CODE})[ \t]+(?P<h>\d{{1,2}}(?:\.5)?)[ \t]*(?:hours?|hrs?|h)"
    r"(?:[ \t]*[1-9]\d?[ \t]*s)?[ \t]*\n[\s]*司机收[ \t]*(?:RM[ \t]*)?"
    r"(?P<base>\d{1,7})(?:[ \t]*[+]\s*(?:RM[ \t]*)?(?P<fee>\d{1,7}))?", _FLAGS)
_OUTCALL_DEPART = re.compile(r"(?:现在出发|現在出發)[。.!！]?", _FLAGS)
_OUTCALL_LOBBY = re.compile(
    r"(?:[@\w\-]+[ \t]+)?(?P<clock>\d{1,2}(?:[.:]\d{2})?[ \t]*[ap]m|\d{1,2}:\d{2})[ \t]+lobby[.!]?", _FLAGS)
_DISPATCH_AMOUNT = r"(?:rm[ ]*)?([0-9]{1,7})"
_LONG_DISPATCH = re.compile(
    rf"send now\n[^\n]{{2,200}}\n(?P<worker>{_CODE})\n24[ ]*(?:h|hrs?|hours?)[ ]+{_DISPATCH_AMOUNT}\n"
    rf"fee[ ]+{_DISPATCH_AMOUNT}\n(?:ttl|total)[ ]+{_DISPATCH_AMOUNT}"
    rf"(?:\n(?:depo|deposit)[ ]+{_DISPATCH_AMOUNT}\n{_DISPATCH_AMOUNT}[ ]*-[ ]*{_DISPATCH_AMOUNT}"
    rf"[ ]*=[ ]*(?:blc|balance)[ ]*{_DISPATCH_AMOUNT})?", _FLAGS)


_NOW_SEND_PACKAGE = re.compile(
    r"(?P<code>[0-9]{2,4}|MM)\s+(?:now send|send now)\s+"
    r"(?P<venue>[^\n?？=@+]{1,90}?)\s+(?P<hours>6|8|12)\s*(?:hours?|hrs?|h)\s*"
    r"(?P<sessions>[1-9]\d?)\s*s\s+(?:rm\s*)?(?P<base>[1-9]\d{0,6})\s*\+\s*"
    r"(?:rm\s*)?(?P<fee>\d{1,7})\s*=\s*(?:rm\s*)?(?P<total>\d{1,7})", _FLAGS)


_ZH_DISPATCH = re.compile(
    r"(?P<code>[0-9]{2,4}|MM)\s+(?:包夜\s*)?现在送\s*(?P<hours>6|8|12)\s*(?:小时|小時)"
    r"\s+(?P<venue>[^\n?？=@+]{1,90}?)\s+(?:rm\s*)?(?P<base>[1-9]\d{0,6})"
    r"\s*\+\s*(?:rm\s*)?(?P<fee>\d{1,7})(?:\s*=\s*(?:rm\s*)?(?P<total>\d{1,7}))?", _FLAGS)


def _immediate_package(text):
    if len(text) > 300 or _NONBOOKING.search(text):
        return None
    match = _NOW_SEND_PACKAGE.fullmatch(text.strip()) or _ZH_DISPATCH.fullmatch(text.strip())
    if not match or not any(c.isalpha() for c in match["venue"]):
        return None
    if re.search(r"\b(?:cc|hold|tomorrow|tbc|test)\b|明天|取消|待定", match["venue"], _FLAGS):
        return None
    if match["total"] and int(match["base"]) + int(match["fee"]) != int(match["total"]):
        return None
    return match


def _long_dispatch(text):
    """An immediate departure with a destination, worker code, and verifiable whole-ringgit prices."""
    if len(text) > 600 or _NONBOOKING.search(text):
        return None
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    match = _LONG_DISPATCH.fullmatch("\n".join(lines))
    if not match:
        return None
    code, base, fee, total, deposit, declared_total, deducted, balance = match.groups()
    base, fee, total = int(base), int(fee), int(total)
    if base == 0 or base + fee != total:
        return None
    if deposit is not None and (int(declared_total) != total or int(deposit) != int(deducted)
                                or total - int(deposit) != int(balance)):
        return None
    return code.upper(), base, fee


_WORK_OVN = re.compile(r"OVN\s+([1-9]\d?)\s*H(?:\s*([1-9]\d?)\s*S)?", _FLAGS)
_RM = r"(\d{1,9}|\d{1,3}(?:,\d{3}){1,2})"
_WORK_PRICE = re.compile(rf"RM\s*{_RM}(?:\s*\+\s*(?:RM\s*)?{_RM}\s*(车费|車費|交通费|transport)?)?", _FLAGS)
_WORK_SLOT = re.compile(
    r"(?P<period>凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*(?P<hour>\d{1,2})"
    r"(?:(?:点|點|时)(?:(?P<half>半)|(?P<zh_minute>\d{1,2})分?)?|:(?P<minute>\d{2}))?"
    r"\s*(?P<ampm>am|pm)?\s*(?P<service>送到\s*\S.*|客人自接|进场|外出\s*\S.*)", _FLAGS)
_NONBOOKING = re.compile(
    r"[?？]|取消|撤销|改期|改到|改成|询价|问价|报价|多少钱|请问|能否|可否|是否|有空|暂定|待定|待确认|未确认|不确定|如果|假设|示例|不要|不订|没订|不送|吗|"
    r"\b(?:quote|cancel\w*|reschedule\w*|tentative|pending|maybe|if|example|available)\b", _FLAGS)
_WORK_HINT = "这条工作群过夜单尚未登记。请核对编号、时段、金额和安排，按完整格式重发。"
_WORK_HINT_EN = "Overnight booking not recorded. Check the code, times, amount and arrangements, then resend the complete booking."


@dataclass(frozen=True)
class WorkOvernight:
    code: str
    agent: str
    start: datetime
    minutes: int
    service: str
    base: int
    supplement: int


_COMPACT_DAY = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{4}))?(?:\s*\([A-Za-z]+\))?")
_COMPACT_TIME = r"(?P<clock>\d{1,2}(?:[.:]?\d{2})?\s*[ap]m|\d{1,2}:\d{2})"
_COMPACT_HOURS = r"(?P<hours>[1-9]\d?)\s*(?:hours?|hrs?|h)"
_COMPACT_MODE = r"(?P<mode>ic|incall|oc|outcall)"
_COMPACT_OVN = r"(?:ovn|overnight)\.?"
_COMPACT_AMOUNT = rf"(?:rm\s*)?{_RM}"
_COMPACT_PRICE = re.compile(rf"{_COMPACT_AMOUNT}\s*\+\s*{_COMPACT_AMOUNT}\s*=\s*{_COMPACT_AMOUNT}", _FLAGS)
_COMPACT_BASE = r"(?:rm\s*)?(?P<price>\d{1,9}|\d{1,3}(?:,\d{3}){1,2})"
_COMPACT_PACKAGE = rf"{_COMPACT_OVN}\s+(?:{_COMPACT_MODE}\s+)?{_COMPACT_HOURS}"
_COMPACT_SINGLE = [
    re.compile(rf"(?P<code>{_CODE})\s+{body}", _FLAGS)
    for body in (rf"{_COMPACT_MODE}\s+{_COMPACT_OVN}\s+{_COMPACT_HOURS}\s+{_COMPACT_BASE}\s+{_COMPACT_TIME}",
                 rf"{_COMPACT_PACKAGE}\s+{_COMPACT_TIME}\s+{_COMPACT_BASE}",
                 rf"{_COMPACT_PACKAGE}\s+{_COMPACT_BASE}\s+{_COMPACT_TIME}",
                 rf"{_COMPACT_TIME}\s+{_COMPACT_HOURS}\s+(?:{_COMPACT_MODE}\s+)?{_COMPACT_OVN}\s+{_COMPACT_BASE}")
]
_COMPACT_ARRIVAL = re.compile(
    rf"(?P<code>{_CODE})\s+{_COMPACT_HOURS}\s+(?:oc|outcall)\s+{_COMPACT_TIME}\s*(?:到|到达|到達|reach)", _FLAGS)


_LONG_TERM_LINE = re.compile(r"(?m)^\s*(?:6|8|10|12)\s*(?:hours?|hrs?|h|小时|小時)\s*$", _FLAGS)
_ROOM_PACKAGE = re.compile(r"(?m)^[ \t]*(?P<hours>6|8|10|12)[ \t]*(?:hours?|hrs?|h)[ \t]*/[ \t]*(?P<sessions>[1-9]\d?)[ \t]*s[ \t]*$", _FLAGS)
_ROOM_TIME_CODE = re.compile(rf"{_COMPACT_TIME}\s+(?P<code>[0-9]{{2,4}}|MM)", _FLAGS)
_ROOM_ADDRESS_NOTE = re.compile(r"(?:blk|block|room|房号|房號)\s*(?:顾客|顧客|客人)?\s*(?:等下|稍后|稍後)\s*再?\s*(?:update|通知|更新)", _FLAGS)
_ROOM_CONTACT_NOTE = re.compile(r"(?:cus(?:tomer)?\s*[:：]\s*[^@\n]{1,48}|[\w .-]{0,48}@[A-Za-z0-9_]{3,32})", re.I)


_ARRIVAL_PACKAGE = re.compile(
    rf"{_COMPACT_TIME}[ \t]+(?:reach|arrive)[ \t]+(?P<length>6|8|12)[ \t]*(?:hours?|hrs?|h)"
    r"[ \t]+(?P<count>[1-9]\d?)[ \t]*(?:shots?|s)\b", _FLAGS)


_RECEIPT_ARRIVAL = re.compile(rf"{_COMPACT_TIME}[ \t]+(?:reach|arrive)[ \t]*(?:\n|$)", _FLAGS)
_RECEIPT_AMOUNT = r"(?:rm[ \t]*)?(\d{1,7})"
_RECEIPT_FIELDS = re.compile(
    rf"(\d{{2,4}}|MM)\n(6|8|10|12)[ \t]*(?:hours?|hrs?|h)[ \t]*{_RECEIPT_AMOUNT}\n"
    rf"(?:fee|driver fee)[ \t]*{_RECEIPT_AMOUNT}\n(?:ttl|total)[ \t]*{_RECEIPT_AMOUNT}"
    rf"(?:\n(?:depo|deposit)[ \t]*{_RECEIPT_AMOUNT}\n{_RECEIPT_AMOUNT}[ \t]*-[ \t]*{_RECEIPT_AMOUNT}"
    rf"[ \t]*=[ \t]*(?:blc|balance)[ \t]*{_RECEIPT_AMOUNT})?", _FLAGS)


def _receipt_overnight(lines, posted):
    if not 6 <= len(lines) <= 10:
        return None
    headers = [(i, match) for i, line in enumerate(lines)
               if (match := _RECEIPT_ARRIVAL.fullmatch(line))]
    if len(headers) != 1:
        return None
    index, header = headers[0]
    body = lines[:index] + lines[index + 1:]
    # Older dispatches can end with a contact after the venue.
    for candidate in (body, body[:-1] if re.fullmatch(r"[^@\d\n]{0,64}@[A-Za-z0-9_]{3,32}", body[-1]) else []):
        for i, venue in enumerate(candidate):
            fields = _RECEIPT_FIELDS.fullmatch("\n".join(candidate[:i] + candidate[i + 1:]))
            if fields:
                break
        else:
            continue
        break
    else:
        return None
    if (not 2 <= len(venue) <= 180 or not any(char.isalpha() for char in venue)
            or re.fullmatch(r"@[A-Za-z0-9_]+", venue)
            or re.search(r"[=?？]|\b(?:cc|hold|test|tomorrow|tbc|cancel|pending)\b|明天|取消|待定", venue, _FLAGS)
            or _FIELD_CLOCK.search(venue)):
        return None
    code, hours, base, fee, total, deposit, charged, paid, balance = fields.groups()
    hours, base, fee, total = map(int, (hours, base, fee, total))
    if not base or base + fee != total:
        return None
    service = f"Outcall OVN {hours}H；{venue}"
    if deposit is not None:
        if int(charged) != total or int(paid) != int(deposit) or total - int(paid) != int(balance):
            return None
        service += f"；Deposit RM{int(deposit)} / Balance RM{int(balance)}"
    start = _resume_clock(header["clock"], duty_day(posted))
    if not start or start < posted.replace(second=0, microsecond=0) or not _crosses_duty_close(start, hours):
        return None
    return WorkOvernight(code.upper(), "未注明", start, hours * 60, service, base, fee)


def _arrival_package_overnight(lines, posted):
    if len(lines) != 5:
        return None
    header = _ARRIVAL_PACKAGE.fullmatch(lines[0])
    member = re.fullmatch(r"(\d{2,4}|MM)\s*[-:]\s*(?:RM\s*)?([1-9]\d{0,6})", lines[1], _FLAGS)
    driver = re.fullmatch(r"driver(?:\s+fee)?\s*[-:]\s*(?:RM\s*)?(\d{1,7})", lines[2], _FLAGS)
    total = _FIELD_TOTAL.fullmatch(lines[3])
    venue = lines[4]
    if not (header and member and driver and total and len(venue) <= 160 and any(c.isalpha() for c in venue)):
        return None
    if re.search(r"[?？@]|\b(?:cancel|cc|hold|tomorrow|pending|tbc|tbd)\b|取消|明天|待定", venue, _FLAGS):
        return None
    base, fee = int(member[2]), int(driver[1])
    if base + fee != int(total["rm"].replace(",", "")):
        return None
    start = _resume_clock(header["clock"], duty_day(posted))
    hours = int(header["length"])
    if not start or start < posted.replace(second=0, microsecond=0) or not _crosses_duty_close(start, hours):
        return None
    service = f"Outcall OVN {hours}H {header['count']}S；{venue}"
    return WorkOvernight(member[1].upper(), "未注明", start, hours * 60, service, base, fee)


def _room_package_overnight(lines, posted):
    if not 4 <= len(lines) <= 10:
        return None
    header = _ROOM_TIME_CODE.fullmatch(lines[0])
    term = _ROOM_PACKAGE.fullmatch(lines[1])
    price = _WORK_PRICE.fullmatch(lines[2])
    venue = lines[3]
    if not (header and term and price and int(price[1].replace(",", ""))):
        return None
    if (len(venue) > 120 or not re.search(r"\b(?:blk|block|hotel|apartment|tower|residence|homestay|ktv)\b|酒店|公寓", venue, _FLAGS)
            or re.search(r"[@#=]|\b(?:don't|test|tomorrow|cancel)\b|明天|明日", venue, _FLAGS)):
        return None
    notes = []
    for line in lines[4:]:
        if _ROOM_ADDRESS_NOTE.fullmatch(line):
            notes.append(line)
        elif not _ROOM_CONTACT_NOTE.fullmatch(line):
            return None
    start = _resume_clock(header["clock"], duty_day(posted))
    hours = int(term["hours"])
    if not start or start < posted.replace(second=0, microsecond=0) or not _crosses_duty_close(start, hours):
        return None
    service = "；".join([f"Outcall OVN {hours}H{term['sessions']}S", venue, *notes])
    return WorkOvernight(header["code"].upper(), "未注明", start, hours * 60, service,
                         int(price[1].replace(",", "")), int((price[2] or "0").replace(",", "")))


_OVN_MARKER = re.compile(r"\b(?:ovn|overnight|oc|outcall)\b", _FLAGS)


def _itemized_overnight(lines, posted):
    # Independent fields keep room numbers and amounts in payment notes out of the schedule.
    if len(lines) < 4 or not re.fullmatch(r"(?:[0-9]{2,4}|MM)", lines[0], _FLAGS):
        return None
    clocks = [m for line in lines[1:] if (m := re.fullmatch(_COMPACT_TIME, line, _FLAGS))]
    terms = [m for line in lines[1:] if (m := _LONG_TERM_LINE.fullmatch(line))]
    sums = [m for line in lines[1:] if (m := _COMPACT_PRICE.fullmatch(line))]
    if not (len(clocks) == len(terms) == len(sums) == 1):
        return None
    fields = {m[0] for m in (clocks[0], terms[0], sums[0])}
    places = []
    base, fee, total = (int(v.replace(",", "")) for v in sums[0].groups())
    if not base or base + fee != total:
        return None
    for line in lines[1:]:
        if line in fields:
            continue
        if re.fullmatch(r"(?:level|lvl|floor|room)\s+[\w -]{1,32}|[\w -]{1,50}\s+(?:ktv|hotel|club)", line, _FLAGS):
            places.append(line)
        elif not (re.fullmatch(r"(?:send up tips\s+)?customer pay cash", line, _FLAGS)
                  or re.fullmatch(rf"(?:rm\s*)?{total}\s+i transfer to you", line, _FLAGS)):
            return None
    start = _hotel_clock(clocks[0]["clock"], duty_day(posted))
    if start.hour < 3:
        start += timedelta(days=1)
    hours = int(re.search(r"\d+", terms[0][0])[0])
    if start < posted.replace(second=0, microsecond=0) or 3 <= start.hour < 11 or not _crosses_duty_close(start, hours):
        return None
    service = f"OVN {hours}H" + ("；" + " ".join(places) if places else "")
    return WorkOvernight(lines[0].upper(), "未注明", start, hours * 60, service, base, fee)


_CLOCK_PRICE_OVN = re.compile(
    rf"{_COMPACT_TIME}[ \t]+(?P<code>\d{{2,4}}|MM)[ \t]+(?:RM\s*)?(?P<base>[1-9]\d{{1,5}})"
    r"[ \t]*\+[ \t]*(?P<fee>\d{1,5})[ \t]+(?P<hours>6|8|10|12|24)\s*(?:hours?|hrs?|h)"
    r"\s*(?P<sessions>[1-9]\d?)\s*(?:shots?|s)\b", _FLAGS)


def _clock_price_overnight(lines, posted, match):
    notes = [line for line in lines[1:] if not re.fullmatch(r"@[A-Za-z0-9_]{3,32}(?: [^@\d\n]{1,20})?",line)]
    if len(notes)>1 or (notes and (len(notes[0])>120 or not any(c.isalpha() for c in notes[0]) or
            re.search(r"[?？@]|\b(?:cc|out|cancel|pending|tomorrow)\b|明天|取消|待定",notes[0],_FLAGS))):
        return None
    start = _resume_clock(match["clock"], duty_day(posted))
    hours = int(match["hours"])
    if not start or not _crosses_duty_close(start,hours) or start+timedelta(hours=hours)<=posted:
        return None
    service = f"OVN {hours}H{match['sessions']}S" + ("；"+notes[0] if notes else "")
    return WorkOvernight(match["code"].upper(),"未注明",start,hours*60,service,int(match["base"]),int(match["fee"]))


def parse_compact_overnight(text, posted):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or _NONBOOKING.search(text):
        return None
    if (split := _CLOCK_PRICE_OVN.fullmatch(lines[0])):
        return _clock_price_overnight(lines, posted, split)
    if any(_RECEIPT_ARRIVAL.fullmatch(line) for line in lines):
        return _receipt_overnight(lines, posted)
    if _ARRIVAL_PACKAGE.match(lines[0]):
        return _arrival_package_overnight(lines, posted)
    if _ROOM_PACKAGE.search(text):
        order = _room_package_overnight(lines, posted)
        if order:
            return order
    if _LONG_TERM_LINE.search(text):
        try:
            itemized = _itemized_overnight(lines, posted)
        except MorningFormatError:
            itemized = None
        if itemized:
            return itemized
    heading = _COMPACT_DAY.fullmatch(lines[0])
    if heading:
        lines = lines[1:]
    elif len(lines) == 1:
        dated = re.fullmatch(rf"({_CODE})\s+(\d{{1,2}}/\d{{1,2}}(?:/\d{{4}})?)\s+(.+)", lines[0], _FLAGS)
        if dated:
            heading = _COMPACT_DAY.fullmatch(dated[2])
            lines = [f"{dated[1]} {dated[3]}"]
    supplement = 0
    mode = venue = ""
    compact_text = " ".join(lines)
    match = next((m for pattern in _COMPACT_SINGLE if (m := pattern.fullmatch(compact_text))), None)
    compact_package = match is not None
    if compact_package:
        base = int(match["price"].replace(",", ""))
        kind = (match.groupdict().get("mode") or "").lower()
        mode = {"ic": "Incall", "incall": "Incall", "oc": "Outcall", "outcall": "Outcall"}.get(kind, "")
    elif len(lines) == 3:
        match = _COMPACT_ARRIVAL.fullmatch(lines[0])
        venue = lines[2]
        if (not match or int(match["hours"]) not in (8, 12) or len(venue) > 240
                or not re.search(r"[^\W\d_]", venue) or re.search(r"[@/#:：]", venue)
                or re.fullmatch(r"(?:cc|ok|in|out|off|hold|wait|tbd|tbc|cash|司机收|放工|等下|待补)[.!。！]*", venue, _FLAGS)):
            return None
        price = _COMPACT_PRICE.fullmatch(lines[1])
        if not price:
            return None
        base, supplement, total = (int(v.replace(",", "")) for v in price.groups())
        if base + supplement != total:
            raise OrderError("这条过夜单的金额分项与合计不一致，请核对原单。", "The amounts on this overnight booking do not add up to the total. Please check the original message.")
        mode = "Outcall"
    else:
        return None
    day = duty_day(posted)
    if heading:
        d, m, y = heading.groups()
        # A short date around New Year can belong to the adjacent calendar year.
        year = int(y) if y else day.year + (day.month == 12 and int(m) == 1) - (day.month == 1 and int(m) == 12)
        try:
            day = date(year, int(m), int(d))
        except ValueError as error:
            raise OrderError(_WORK_HINT, _WORK_HINT_EN) from error
    try:
        start = _hotel_clock(match["clock"], day)
    except MorningFormatError as error:
        raise OrderError(_WORK_HINT, _WORK_HINT_EN) from error
    hours = int(match["hours"])
    if 3 <= start.hour < 11 or hours > 24 or not base:
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    if start.hour < 3:
        start += timedelta(days=1)
    end = start + timedelta(hours=hours)
    if not compact_package and start.date() == end.date() and start.hour >= 3:
        return None  # An unlabelled daytime outcall is not an overnight.
    if end <= posted:
        raise OrderError("这个过夜时段已结束。请核对营业日与时间。", "This overnight booking has already ended. Check the business day and time.")
    service = (mode + " " if mode else "") + f"OVN {hours}H" + ("；" + venue if venue else "")
    return WorkOvernight(match["code"].upper(), "未注明", start, hours * 60, service, base, supplement)


def _direct_worker_author(message, *, allow_quote=False):
    sender = message.get("from") or {}
    return (type(sender.get("id")) is int and sender["id"] > 0 and not sender.get("is_bot")
            and not any(message.get(k) for k in ("sender_chat", "via_bot", "sender_business_bot", "is_automatic_forward", "external_reply"))
            and (allow_quote or not message.get("quote")) and not any(k.startswith("forward_") for k in message))


def _addressed_cancel_reply(message):
    """Allow Telegram user mentions around a cancellation replying to a room order."""
    target = message.get("reply_to_message")
    if not target or source_topic(target) != source_topic(message):
        return False
    body = (message.get("text") or "").encode("utf-16-le")
    mentions = [item for item in message.get("entities", ())
                if item.get("type") in {"mention", "text_mention"}]
    if not mentions:
        return False
    for item in sorted(mentions, key=itemgetter("offset"), reverse=True):
        start = 2 * item["offset"]
        end = start + 2 * item["length"]
        if not 0 <= start < end <= len(body):
            return False
        body = body[:start] + b" \x00" + body[end:]
    return body.decode("utf-16-le").strip().casefold() in {"cc", "取消"}


def _numbered_checkin(text):
    body = re.sub(r"[ \t]+#?(?:bank|cash|b|trf|transfer)$", "", text, flags=_FLAGS)
    return _NUMBERED_IN.fullmatch(body)


def _checkin_text(text):
    if not text or len(text) > 100 or len(text.splitlines()) != 1:
        return ""
    text = unicodedata.normalize("NFKC", text).casefold().strip()
    return " ".join(text.rstrip("!.。✅✔️ ").split())


_START_PHRASE = re.compile(
    r"(?:(?:already )?started(?: now| already)?|start(?: now)?|in|w|checked[ -]?in|check[ -]in"
    r"|(?:the )?(?:job|session)(?: has)?(?: already)? started"
    r"|(?:i'm|i am|i’m) with (?:the )?(?:customer|client)(?: now)?"
    r"|(?:the )?(?:customer|client|guest)(?: is| already)? (?:in|checked in)"
    r"|(?:已经|已經|已)?(?:开始了|開始了|开单了|開單了|签到|簽到)"
    r"|(?:客人|顾客|顧客)(?:已经|已經|已)?(?:进房了|進房了)"
    r"|(?:sesi )?(?:dah|sudah) (?:mula|start)"
    r"|เริ่มแล้ว(?:ค่ะ|ครับ|นะคะ)?|ลูกค้าเข้าห้องแล้ว(?:ค่ะ|ครับ)?"
    r"|đã bắt đầu|khách đã vào phòng)"
)


def _canonical_work_checkin(text):
    """Map an affirmative whole message to the existing booking grammar."""
    match = _START_PHRASE.match(_checkin_text(text))
    if not match:
        return None
    suffix = match.string[match.end():]
    body = re.sub(r"[ \t]+#?(?:bank|cash|b|trf|transfer)$", "", "in" + suffix, flags=_FLAGS)
    if body == "in" or _NUMBERED_IN.fullmatch(body) or _REVIEW_CHECKIN.fullmatch(body):
        return body
    return None


# A job label can list several sequence numbers. These labels identify the visit;
# the duration comes from the booking or an explicit time unit.
_HISTORY_JOB = r"[1-9]\d?(?:[.,-][1-9]\d?){0,11}"
_HISTORY_PREFIX = re.compile(
    rf"(?P<action>in|out|w|fn|f:)[ :/]*(?P<job>{_HISTORY_JOB})"
    r"(?:(?:\s*[/_]\s*|\s+)(?:rm\s*)?(?P<amount>[1-9]\d{1,5}))?", _FLAGS)
_HISTORY_POSTFIX = re.compile(
    rf"(?P<job>{_HISTORY_JOB})\s*(?P<action>in|out)(?:[ /]*(?:rm\s*)?(?P<amount>[1-9]\d{{1,5}}))?", _FLAGS)


def _historical_work_signal(text):
    """Read structured start/end reports without treating room chatter as a visit."""
    body = _checkin_text(text)
    if not body or not body[0].isascii():
        return None
    body = re.sub(r"\s*(?:[#%](?:bank|b)|/b|/tf)\Z", "", body)
    minutes = None
    duration = re.search(r"(?:\s*/\s*|\s+)([1-9]\d?)\s*(?:h|hrs?|hours?)\Z", body)
    if duration:
        hours = int(duration[1])
        if hours > 24:
            return None
        minutes = hours * 60
        body = body[:duration.start()]
    # Keep the three-person indicator distinct from a decimal/list job number.
    body = re.sub(r"^(in\s*[1-9][0-9.,-]*)\s+ovn\s*(?:rm\s*)?([1-9]\d{1,5})$", r"\1/\2", body)
    body = re.sub(r"(?<=\d)\.3p(?=/|$)", "", body)
    # In3/2s/320 reports job 3, two sessions and RM320. Only hours set duration.
    body = re.sub(r"(?<=\d)\s*/\s*[1-9]\d?\s*s\s*/\s*(?=(?:rm\s*)?[1-9]\d{1,5}$)", "/", body)
    body = re.sub(r"^(out\s*\d+)\s*/\s*[1-9]\s*/\s*(?=(?:rm\s*)?\d{2,6}$)", r"\1/", body)
    match = _HISTORY_PREFIX.fullmatch(body) or _HISTORY_POSTFIX.fullmatch(body)
    if not match:
        return None
    job = match["job"]
    if "-" in job:
        limits = re.fullmatch(r"(\d+)-(\d+)", job)
        if not limits:
            return None
        first, last = map(int, limits.groups())
        if not 0 < last - first <= 12:
            return None
        job = ".".join(str(value) for value in range(first,last+1))
    job = job.replace(",", ".")
    action = "out" if match["action"] in {"out","fn","f:"} else "in"
    signal = action + job + ("/" + match["amount"] if match["amount"] else "")
    return signal, minutes


def _personal_checkin(text):
    """Split a short personal expression from an optional job/price pair."""
    body = _checkin_text(text)
    if not body or _canonical_work_checkin(body):
        return None
    priced = re.search(r"\s*([1-9]\d?(?:\.\d{1,2})?)\s*/\s*(?:rm\s*)?([1-9]\d{0,5})$", body)
    phrase = body[:priced.start()].strip() if priced else body
    if not 1 <= len(phrase) <= 24 or len(phrase.split()) > 3 or not all(
            ch == " " or unicodedata.category(ch)[0] in "LM" for ch in phrase):
        return None
    if re.search(r"\b(?:no|not|never|wait\w*|later|out|off|cancel\w*|cc|done|stop|finish\w*|"
                 r"ok(?:ay)?|cash|bank|paid|tips?|transfer|book\w*|mirror|extend|room|work|when|will|can|belum|tunggu)\b"
                 r"|还没|還沒|没有|沒有|未|不|等|吗|嗎|取消|结束|結束|放工|下班|ยังไม่|รอ|ยกเลิก|chưa", phrase):
        return None
    return phrase, f"in{priced[1]}/{priced[2]}" if priced else "in"


def _can_record_work_reply(message, owner):
    if not owner or not _direct_worker_author(message, allow_quote=True):
        return False
    sender = message["from"]["id"]
    original = message.get("reply_to_message") or {}
    return sender == owner or (
        _direct_worker_author(original) and original["from"]["id"] == sender
        and original.get("chat", {}).get("id") == message["chat"]["id"]
    )


def _shift_review_reference(message, owner):
    original = message.get("reply_to_message") or {}
    if (not _direct_worker_author(original) or not _can_record_work_reply(message, owner)
            or message.get("edit_date") or original.get("chat", {}).get("id") != message["chat"]["id"]
            or source_topic(original) != source_topic(message)):
        return None
    mid, posted = original.get("message_id"), original.get("date")
    if (type(mid) is int and 0 < mid < message["message_id"] and type(posted) is int
            and 0 < posted <= message["date"]):
        return mid, posted, source_topic(message)
    return None


def _work_confirmation_lines(message):
    if not group(message) or not _direct_worker_author(message):
        return None
    return _work_overnight_lines(message.get("text") or "")


def _work_overnight_lines(text):
    if "\n" not in text or "ovn" not in text.lower() or _NONBOOKING.search(text):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if (len(lines) < 4 or len(lines[0]) > 64 or not valid_code(lines[1])
            or not re.match(r"OVN\b", lines[2], _FLAGS) or not lines[3].upper().startswith("RM")):
        return None
    return lines


_WORK_CLOCK_FIELD = r"(?P<clock>\d{1,2}(?:[:.]\d{2}|\d{2})?[ \t]*[ap]m|\d{1,2}:\d{2})"
_WORK_PRICE_FIELD = r"(?P<price>(?:rm[ \t]*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
_BOOK_LABEL = r"(?:book(?:ed|ing)?\b|预约|預約|预订|預訂)[ \t:：-]*"
_BOOK_CODE_CLOCK = rf"(?P<code>{_CODE})[ \t]+(?:at[ \t]+|@[ \t]*)?{_WORK_CLOCK_FIELD}"
_EXPLICIT_BOOKING = re.compile(
    rf"(?:{_BOOK_LABEL})?{_BOOK_CODE_CLOCK}[ \t,，]+(?:收[ \t]*)?{_WORK_PRICE_FIELD}"
    r"(?:[ \t]+(?:(?P<duration>\d+(?:\.\d+)?(?:h|hrs?))|[1-9]\d?s|cash|bank|#b|#bank))?", _FLAGS)
_MISSING_BOOKING_PRICE = re.compile(rf"{_BOOK_LABEL}{_BOOK_CODE_CLOCK}", _FLAGS)
_REVIEW_CHECKIN = re.compile(
    r"(?:in|check[ -]?in)[ \t]*(?:#?[1-9]\d?(?:\.\d{1,2})?[ \t]*(?:/|[ \t]+)[ \t]*)?"
    r"(?:rm[ \t]*)?[1-9]\d{1,5}(?:[ \t]+#?(?:bank|cash|b|trf|transfer))?", _FLAGS)
_REVIEW_SHIFT = re.compile(
    r"(?:(?:hi|boss|brother|sorry|today|now)[ ,!]+)*(?:i(?:['’]m| am)?\s+(?:(?:will|already|just|have|am)\s+)?"
    r"(?:(?:start(?:ing)?|finish(?:ed|ing)?|stop(?:ped|ping)?|resume|end(?:ed|ing)?)\s+(?:work(?:ing)?|my shift)\b"
    r"|(?:off duty|off work|done for (?:today|the day)|clock(?:ed|ing)? (?:in|out))\b)"
    r"|my (?:work )?shift (?:starts?|ends?|begins?|finishes?)\b|"
    r"我(?:今天|今晚|现在|現在|刚刚|剛剛|已经|已經|要|先|打算|准备|準備|想|\s)*(?:收工|放工|下班|上班|开工|開工)|"
    r"(?:วันนี้)?(?:หนู|ฉัน|ผม)\s*(?:จะ|เพิ่ง|ขอ)?\s*(?:เลิกงาน|เข้างาน|เริ่มงาน|เริ่มทำงาน))", _FLAGS)
_REVIEW_QUESTION = re.compile(
    r"[?？]|(?:吗|嗎|是否|如果|几点|幾點|ไหม|หรือเปล่า)|"
    r"\b(?:if|whether|what|why|how|when|maybe|might|not|never|yesterday|example)\b|n['’]t\b", _FLAGS)
_WORK_PACKAGE_FIELD = rf"{_DURATION}(?:[ \t]*[1-9]\d?[ \t]*s)?"
_WORK_CODE_CLOCK_PACKAGE = re.compile(
    rf"(?P<code>{_CODE})[ \t]+(?P<clock>{_AM_PM_CLOCK}|\d{{1,2}}[.:]\d{{2}}|\d{{3,4}}[ap]m)"
    rf"\s+{_WORK_PACKAGE_FIELD}[ \t]*{_WORK_PRICE_FIELD}", _FLAGS)
_WORK_TIME_LAST = re.compile(
    rf"(?P<code>{_CODE})[ \t]+(?:[1-9]\d?[ \t]*shots?[ \t]+)?{_WORK_PACKAGE_FIELD}[ \t]+{_WORK_PRICE_FIELD}[ \t]+{_WORK_CLOCK_FIELD}", _FLAGS)
_WORK_TIME_FIRST = re.compile(
    rf"{_WORK_CLOCK_FIELD}[ \t]+(?P<code>{_CODE})[ \t]+{_WORK_PACKAGE_FIELD}[ \t]+{_WORK_PRICE_FIELD}", _FLAGS)
_WORK_SESSIONS_PRICE = re.compile(
    rf"(?P<code>{_CODE})[ \t]+{_WORK_CLOCK_FIELD}\s+"
    rf"(?:{_DURATION}[ \t]*)?[1-9]\d?[ \t]*s[ \t]+{_WORK_PRICE_FIELD}", _FLAGS)
_WORK_SESSIONS_LAST = re.compile(
    rf"(?P<code>{_CODE})[ \t]+(?P<clock>{_AM_PM_CLOCK}|\d{{1,2}}:\d{{2}})[ \t]+"
    rf"(?P<price>(?:rm[ \t]*)?[0-9]+)[ \t]+{_DURATION}[ \t]*[1-9]\d?[ \t]*s", _FLAGS)
_WORK_PAYMENT_NOTE = (
    r"cash|现金|現金|tng|duitnow|bank transfer|转账|轉賬|轉帳|"
    r"credit card|debit card|刷卡|e-?wallet|电子钱包|電子錢包"
)
_WORK_CLIENT_NOTE = (
    r"(?:(?:中国人|中國人|华人|華人)[ \t]*)?(?:生客|新客|熟客|老客人?|回头客|回頭客)|"
    r"(?:regular|returning|repeat) customer"
)
_WORK_ORDER_NOTE = re.compile(rf"{_WORK_PAYMENT_NOTE}|{_WORK_CLIENT_NOTE}", _FLAGS)
_WORK_LABELED_NOTE = re.compile(
    r"(?:备注|備註|顾客(?:备注)?|顧客(?:備註)?|客户(?:备注)?|客戶(?:備註)?|付款(?:方式)?|"
    r"notes?|remarks?|customer(?:[ \t]+notes?)?|payment(?:[ \t]+(?:method|mode))?)"
    r"[ \t]*[:：][ \t]*(?P<value>[^\n]+)", _FLAGS)
_WORK_NOTE_VALUE = re.compile(
    rf"{_WORK_PAYMENT_NOTE}|{_WORK_CLIENT_NOTE}|regular|returning|repeat|"
    r"(?:prefers|speaks)[ \t]+(?:english|mandarin|cantonese|thai|malay)|"
    r"(?:讲|講|说|說)(?:英文|英语|英語|中文|华语|華語|泰语|泰語)", _FLAGS)


def _is_work_order_note(line):
    if _WORK_ORDER_NOTE.fullmatch(line):
        return True
    labeled = _WORK_LABELED_NOTE.fullmatch(line)
    if not labeled:
        return False
    # Even a labeled remark may change the requested time or cancel the job.
    # Every value must be a recognized piece of customer or payment information.
    values = re.split(r"[，,、；;]|\band\b", labeled["value"], flags=_FLAGS)
    return all(_WORK_NOTE_VALUE.fullmatch(value.strip()) for value in values)


_ARRIVAL_LAST = re.compile(
    rf"(?P<code>{_CODE})\s+(?:rm\s*)?(?P<price>[1-9]\d{{1,5}})\s+"
    r"(?P<hour>\d{1,2})[.:](?P<minute>[0-5]\d)\s*(?P<period>am|pm)?\s*到", _FLAGS)


# Minute counts in this compact room format are ETAs. Hours are service
# durations and shots are session counts. The field order is immaterial.
_ROOM_ETA_FIELD = re.compile(
    r"(?P<delay>[1-9]\d?)\s*(?:minutes?|mins?|分钟|分鐘)"
    r"|(?P<hours>[1-9]\d?)\s*(?:hours?|hrs?|h|小时|小時)"
    r"|(?P<sessions>[1-9]\d?)\s*(?:shots?|sessions?|s|次)"
    r"|rm\s*(?P<price>[1-9]\d{1,5})(?!\d)"
    r"|(?P<number>MM|[0-9]{2,6})(?!\w)"
    rf"|(?P<note>{_WORK_PAYMENT_NOTE}|{_WORK_CLIENT_NOTE})", _FLAGS)


_MENU_BOOKING = re.compile(
    rf"(?P<code>{_CODE})\s+(?P<clock>{_AM_PM_CLOCK}|\d{{1,2}}:\d{{2}})\s+"
    r"(?:rm\s*)?(?P<first>[1-9]\d{1,4})(?:[ \t]*/[ \t]*[1-9]\d{1,4}){1,5}"
    r"(?:\s+(?:cus|customer) (?:maybe |may )?(?:will )?pay (?:sgd|rm|cash))?", _FLAGS)


def _menu_booking(text, posted):
    menu = _MENU_BOOKING.fullmatch(text.strip())
    if menu and posted:
        # Parse the clock using the normal order rules. A price list is not a confirmed price.
        try:
            order = parse_order(f"{menu['code']} {menu['clock']} {menu['first']}", datetime.fromtimestamp(posted, MYT))
        except OrderError:
            return None
        if order:
            return replace(order, amount="")


def _stacked_room_order(text):
    """Read a source label followed by the ordinary order fields on separate lines."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 5 or _NONBOOKING.search(text) or _REVIEW_QUESTION.search(text):
        return None
    source, code, clock, price, sessions = lines
    if (not re.fullmatch(r"[^\s/@?？]{1,64}", source) or source.isdigit()
            or source.casefold() in {"cc", "hold", "off", "out", "no", "cancelled", "wait", "pending"}
            or not re.fullmatch(r"[0-9]{2,4}|MM", code, _FLAGS)
            or not re.fullmatch(_WORK_CLOCK_FIELD, clock, _FLAGS)
            or not re.fullmatch(_WORK_PRICE_FIELD, price, _FLAGS)
            or not re.fullmatch(r"[1-9]\d?\s*s", sessions, _FLAGS)):
        return None
    return f"{code} {clock} {price}"


def _work_order_lines(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    while len(lines) > 1 and _is_work_order_note(lines[-1]):
        lines.pop()
    return lines


def _compact_room_fields(lines):
    if not lines:
        return None
    body = unicodedata.normalize("NFKC", " ".join(lines))
    if len(body) > 240:
        return None
    fields = {}
    bare = []
    offset = 0
    while offset < len(body):
        field = _ROOM_ETA_FIELD.match(body, offset)
        if not field or field.lastgroup in fields:
            return None
        kind = field.lastgroup
        if kind == "number":
            bare.append((offset, field[kind]))
        elif kind != "note":
            fields[kind] = field[kind]
        offset = field.end()
        if offset < len(body) and not body[offset].isspace():
            # Packages like 2h2s are common. Separate all other fields.
            if kind != "hours" or not re.match(r"[1-9]\d?\s*(?:shots?|sessions?|s|次)(?:\s|$)", body[offset:], _FLAGS):
                return None
        while offset < len(body) and body[offset].isspace():
            offset += 1
    return fields, bare


def _relative_room_line(lines, posted):
    parts = _compact_room_fields(lines)
    if not parts or type(posted) is not int:
        return None
    fields, bare = parts
    if "delay" not in fields:
        return None
    if "price" not in fields:
        # Two unlabelled numbers have a clear role only in the code-first form.
        if len(bare) != 2 or bare[0][0] != 0 or not re.fullmatch(r"[1-9]\d{1,5}", bare[-1][1]):
            return None
        fields["price"] = bare.pop()[1]
    if len(bare) != 1 or not re.fullmatch(r"[0-9]{2,4}|MM", bare[0][1], _FLAGS):
        return None
    code = bare[0][1]
    sent = datetime.fromtimestamp(posted, MYT).replace(second=0, microsecond=0)
    start = sent + timedelta(minutes=int(fields["delay"]))
    duration = f" {fields['hours']}h" if "hours" in fields else ""
    return f"{code} {start:%Y-%m-%d %H:%M} {fields['price']}{duration}"


_DISPATCH_LANGUAGE = re.compile(
    r"(?:给你(?:安排)?一(?:个客人|单)|給你(?:安排)?一(?:個客人|單)|安排(?:一个|一位)客人|"
    r"这单给你|這單給你|新单|新單|出单|出單|(?:客人|顾客|顧客)(?:已经|已經|已)?(?:出发|出發|在路上)|"
    r"new booking|booking confirmed|customer (?:is )?on (?:the|his|her) way)"
    r"|(?:book(?:ing)?|预约|預約)(?=\s|$)", _FLAGS)


def _partial_room_fields(text, code, *, linked=False):
    """Read a native room dispatch using its binding and independent pieces of evidence."""
    if not text or len(text)>240 or _NONBOOKING.search(text) or _REVIEW_QUESTION.search(text):
        return None
    lines = _work_order_lines(text)
    if any(_is_work_order_note(line) for line in lines[:-1]):
        return None
    body = unicodedata.normalize("NFKC", " ".join(lines)).replace(",", " ")
    night = re.search(r"(?<![a-z])(?:ovn|overnight)(?![a-z])|包夜|過夜|过夜",body,_FLAGS)
    if night:
        body=(body[:night.start()]+" "+body[night.end():]).strip()
    intent = _DISPATCH_LANGUAGE.match(body)
    if intent:
        body = body[intent.end():].strip(" :：，,")
    clock = _FIELD_CLOCK.search(body)
    if clock:
        body = (body[:clock.start()] + " " + body[clock.end():]).strip()
    parts = _compact_room_fields([body]) if body else ({}, [])
    if not parts:
        return None
    fields, bare = parts
    named = False
    if bare and bare[0][1].upper()==code:
        named = True
        bare = bare[1:]
    if bare:
        # An unlabelled room number may point elsewhere. Only interpret an
        # unlabelled amount after the explicit worker code in an original.
        if len(bare)!=1 or "price" in fields or not (named or linked) or not re.fullmatch(r"[1-9]\d{1,5}", bare[0][1]):
            return None
        fields["price"] = bare[0][1]
    if clock and "delay" in fields:
        return None
    if clock:
        fields["clock"] = clock["clock"]
    if night:
        fields["overnight"]=True
    if not (intent or linked or (night and fields.keys()-{"overnight"}) or
            (len(fields) >= 2 and ("price" in fields or "sessions" in fields))):
        return None
    return fields


def _dispatch_card_fields(text, code, *, linked=False):
    """Read separate lines in a room card, including a source label and an outcall destination."""
    if not text or len(text)>600 or _NONBOOKING.search(text) or _REVIEW_QUESTION.search(text):
        return None
    lines = _work_order_lines(unicodedata.normalize("NFKC", text))
    fields = {}
    for i, line in enumerate(lines):
        if line.upper() == code:
            key, value = "code", code
        elif m := re.fullmatch(r"(.{1,120}?)\s*\(\s*(outcall|incall)\s*\)", line, _FLAGS):
            if "mode" in fields or not any(c.isalpha() for c in m[1]):
                return None
            fields["mode"] = m[2].capitalize()
            key, value = "venue", m[1].strip()
        elif m := re.fullmatch(rf"{_WORK_CLOCK_FIELD}(?:\s*\(?(?:reach|到达|到達|到)\)?)?", line, _FLAGS):
            key, value = "clock", m["clock"]
        elif m := re.fullmatch(r"(\d{1,2})\s*(?:hours?|hrs?|h|小时|小時)", line, _FLAGS):
            key, value = "hours", m[1]
            if not 1<=int(value)<=24:
                return None
        elif m := re.fullmatch(r"([1-9]\d?)\s*(?:shots?|sessions?|s|次)", line, _FLAGS):
            key, value = "sessions", m[1]
        elif m := _COMPACT_PRICE.fullmatch(line):
            base, fee, total = (int(v.replace(",","")) for v in m.groups())
            if not base or base+fee!=total:
                return None
            fields["fee"] = str(fee)
            key, value = "price", str(base)
        elif m := re.fullmatch(r"rm\s*([1-9]\d{1,5})",line,_FLAGS):
            key, value = "price", m[1]
        elif i==0 and len(lines)>=3 and len(line)<=40 and (not line.isascii() or re.fullmatch(r"[A-Za-z][\w.-]*",line)) and not line.isnumeric():
            key, value = "agent", line
        else:
            return None
        if key in fields:
            return None
        fields[key]=value
    if not ((fields.get("mode") and ("hours" in fields or "clock" in fields or "price" in fields)) or (linked and fields)):
        return None
    fields.pop("code", None)
    return fields


_ROOM_NUMBER_QUESTION = re.compile(
    r"(?:(?:whose|which|what(?:'s| is)?(?: the)?)\s+room(?:\s+(?:no\.?|number))?|"
    r"room\s*(?:no\.?|number|#|[?？])|(?:房间号|房間號|房号|房號)(?:是?多少|是?[几幾][号號]|呢)?|房[间間](?:是?多少|[几幾][号號]|[?？])|"
    r"(?:哪(?:一)?[间間]|[几幾]号|[几幾]號)房(?:[间間])?|(?:哪位|谁|誰)的房(?:[间間])?|"
    r"bilik (?:berapa|mana)|(?:nombor|no\.?) bilik|ห้อง(?:ไหน|อะไร|เบอร์อะไร))"
    r"(?:\s*(?:please|pls|ka|kha|ครับ|คะ|ค่ะ))?[?？!！.。\s]*", _FLAGS)


def _dispatch_service(fields):
    service = " ".join(filter(None,(fields.get("mode"), f"OVN {fields.get('hours',1)}H"
                              + (f"{fields['sessions']}S" if fields.get("sessions") else ""))))
    if fields.get("venue"):
        service += "；"+fields["venue"]
    if "collection" in fields:
        service += f"；已付 RM{fields['deposit']}；司机收 RM{fields['collection']}+{fields['fee']}"
    return service


_PAID_OVN_WAIT = "包夜已订，时间待补"


_DRIVER_COLLECTION = re.compile(
    r"(?P<code>[0-9]{3}|MM)\s+(?P<hours>6|8|10|12|24)\s*h\s*(?P<sessions>[1-9]\d?)\s*s\s+"
    r"(?:总数|總數|总额|總額)\s*[:：]?\s*(?:RM\s*)?(?P<total>\d{1,6})\s+"
    r"已付\s*[:：]?\s*(?:RM\s*)?(?P<deposit>\d{1,6})\s+"
    r"(?:司机收|司機收)\s*[:：]?\s*(?:RM\s*)?(?P<balance>\d{1,6})\s*[+＋]\s*(?:RM\s*)?(?P<fee>\d{1,5})",
    _FLAGS)


def _room_dispatch_patch(text, code, posted, *, linked=False):
    split = _DRIVER_COLLECTION.fullmatch(text.strip())
    if split:
        total, deposit, balance, fee = (int(split[key]) for key in ("total", "deposit", "balance", "fee"))
        if split["code"].upper() != code or total != deposit + balance + fee or deposit + balance <= 0:
            return None
        return {"mode":"Outcall", "overnight":True, "hours":split["hours"], "sessions":split["sessions"],
                "price":str(deposit+balance), "fee":fee, "deposit":deposit, "collection":balance}
    if re.fullmatch(r"[1-9]\d{0,5}", text.strip()):
        return {"price": text.strip()}
    fields = _dispatch_card_fields(text, code, linked=linked)
    if fields is None:
        fields = _partial_room_fields(text, code, linked=linked)
    if fields is None:
        return None
    if "hours" in fields and not 1<=int(fields["hours"])<=24:
        return None
    sent = datetime.fromtimestamp(posted, MYT).replace(second=0, microsecond=0)
    if "clock" in fields:
        start = _resume_clock(fields.pop("clock"),duty_day(sent))
        if not start or start<sent:
            return None
        fields["starts"] = _timestamp(start)
    if "delay" in fields:
        fields["starts"] = _timestamp(sent + timedelta(minutes=int(fields.pop("delay"))))
    return fields


def _ordinary_work_line(text, *, allow_source=True, posted=None):
    """Normalize an ordinary native work order for the shared booking parser."""
    lines = _work_order_lines(text)
    if allow_source and len(lines) == 5:
        stacked = _stacked_room_order("\n".join(lines))
        if stacked:
            return stacked
    relative = _relative_room_line(lines, posted)
    if relative:
        return relative
    package = _WORK_CODE_CLOCK_PACKAGE.fullmatch("\n".join(lines))
    if package:
        return f"{package['code']} {package['clock']} {package['price']} {package['duration']}{package['unit']}"
    # A session count describes the package. Only a separate time unit sets its duration.
    sessions = _WORK_SESSIONS_PRICE.fullmatch("\n".join(lines))
    if sessions:
        duration = f" {sessions['duration']}{sessions['unit']}" if sessions['duration'] else ""
        return f"{sessions['code']} {sessions['clock']} {sessions['price']}{duration}"
    if len(lines) == 1:
        line = lines[0]
    elif len(lines) == 2 and re.fullmatch(_WORK_PRICE_FIELD, lines[1], _FLAGS):
        line = " ".join(lines)
    elif (allow_source and len(lines) == 2 and not _WORK_LABELED_NOTE.fullmatch(lines[0])
            and lines[0].casefold() not in {"cc", "hold", "off", "out", "no"}
            and re.fullmatch(r"[^\s/@?？]{1,64}", lines[0])
            and not _NONBOOKING.search(lines[0])):
        line = lines[1]
    else:
        return None
    arrival = _ARRIVAL_LAST.fullmatch(line)
    if arrival and type(posted) is int:
        sent = datetime.fromtimestamp(posted, MYT).replace(second=0,microsecond=0)
        hour, minute = int(arrival["hour"]), int(arrival["minute"])
        period = (arrival["period"] or "").lower()
        if period and 1 <= hour <= 12:
            hours = [hour%12 + 12*(period == "pm")]
        elif not period and 0 <= hour < 24:
            hours = [hour%12, hour%12+12] if 1 <= hour <= 12 else [hour]
        else:
            return None
        day = duty_day(sent)
        options = [datetime.combine(day + timedelta(days=h<3), time(h,minute), MYT)
                   for h in hours if h >= 11 or h < 3]
        upcoming = [t for t in options if t >= sent]
        if len(upcoming) == 1:
            return f"{arrival['code']} {upcoming[0]:%Y-%m-%d %H:%M} {arrival['price']}"
        return None
    match = _WORK_TIME_LAST.fullmatch(line) or _WORK_SESSIONS_LAST.fullmatch(line) or _WORK_TIME_FIRST.fullmatch(line)
    if match:
        return f"{match['code']} {match['clock']} {match['price']} {match['duration']}{match['unit']}"
    return line


def _quoted_work_order(message, original, *, room_code=None):
    posted = original.get("date")
    if (type(posted) is not int or type(message.get("date")) is not int or not 0 < posted <= message["date"]
            or original.get("edit_date") or not _direct_worker_author(original)
            or (source_topic(original) or 1) != (source_topic(message) or 1)):
        return None
    text = original.get("text") or (original.get("caption") if original.get("photo") else "") or ""
    line = _ordinary_work_line(text, posted=posted)
    if room_code:
        fields = text.strip().splitlines()
        if (1 <= len(fields) <= 2 and (len(fields) == 1 or re.fullmatch(r"[A-Za-z]{2,12}", fields[1].strip()))
                and _WORK_SESSIONS_PRICE.fullmatch(f"{room_code} {fields[0].strip()}")):
            line = _ordinary_work_line(f"{room_code} {fields[0].strip()}")
    if line and not _NONBOOKING.search(text):
        try:
            order = parse_order(line, datetime.fromtimestamp(posted, MYT))
        except OrderError:
            return None
        if order and not order.overnight:
            return order


def parse_work_overnight(lines, sent_at):
    if len(lines) != 5:
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    agent, code, package, price, movement = lines
    term = _WORK_OVN.fullmatch(package)
    amount = _WORK_PRICE.fullmatch(price)
    slot = _WORK_SLOT.fullmatch(movement)
    if not term or int(term[1]) > 24 or not amount or not slot:
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    if not re.search(r"(?:点|點|时|:|[ap]m)", movement[:slot.start("service")], _FLAGS):
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    hour = int(slot["hour"])
    minute = 30 if slot["half"] else int(slot["minute"] or slot["zh_minute"] or 0)
    period = slot["period"]
    ampm = slot["ampm"]
    if hour > 23 or minute > 59 or (period and ampm) or ((period or ampm) and not 1 <= hour <= 12):
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    if period or ampm:
        pm = period in ("下午", "傍晚", "晚上") or (ampm or "").lower() == "pm"
        if period == "中午" and hour != 12:
            raise OrderError("「中午」的时段需要核对，请用 24 小时时间重发，例如 13:00。", "Please clarify the midday start time using a 24-hour time, e.g. 13:00.")
        if hour == 12 and period in ("早上", "上午", "下午", "傍晚"):
            raise OrderError("这条过夜单尚未登记。请用 00:00 或 12:00 明确午夜或中午。", "Overnight booking not recorded. Use 00:00 for midnight or 12:00 for noon.")
        hours = [0 if period == "晚上" and hour == 12 else hour % 12 + 12 * (pm or period == "中午")]
    elif 1 <= hour <= 12 and slot["minute"] is None:
        hours = [hour % 12, hour % 12 + 12]
    else:
        hours = [hour]
    now = sent_at.astimezone(MYT).replace(second=0, microsecond=0)
    day = duty_day(now)
    choices = [datetime.combine(day + timedelta(days=h < 3), time(h, minute), MYT)
               for h in hours if h >= 11 or h < 3]
    starts = [start for start in choices if start >= now]
    if len(starts) != 1:
        raise OrderError("这条过夜单尚未登记。开始时间不明确或不在剩余营业时段，请核对后用 24 小时时间重发。", "Overnight booking not recorded. Please check that the start time is within the remaining business hours and resend it using a 24-hour time.")
    base = int(amount[1].replace(",", ""))
    supplement = int((amount[2] or "0").replace(",", ""))
    if base == 0:
        raise OrderError(_WORK_HINT, _WORK_HINT_EN)
    service = f"OVN {term[1]}H" + (f" {term[2]}S" if term[2] else "") + "；" + slot["service"]
    if amount[3]:
        service += "；附加为车费"
    return WorkOvernight(code.upper(), agent, starts[0], int(term[1]) * 60, service, base, supplement)


_PAIR_CODES = re.compile(rf"({_CODE})\s*[&＆+]\s*({_CODE})", _FLAGS)
_PAIR_BRIEF = re.compile(
    rf"Book\s+({_CODE})\s+(?:[&+]\s*)?({_CODE})\s+(?:OVN|overnight)\s+([1-9]\d?)\s*(?:h|hrs?|hours?)\s+(.+)", _FLAGS)
_PAIR_SERVICE = re.compile(r"(Outcall|Incall)\s+(?:overnight|OVN)\s+([1-9]\d?)\s*(?:h|hrs?|hours?)\s*([1-9]\d?)\s*S", _FLAGS)
_PAIR_MONEY = re.compile(rf"(?:RM\s*)?{_RM}\s*\+\s*(?:RM\s*)?{_RM}\s*\+\s*(?:RM\s*)?{_RM}\s*=\s*(?:RM\s*)?{_RM}", _FLAGS)
_PAIR_HINT = "这条双编号过夜单尚未登记。请核对两个编号、开始时间、时长及金额明细。"
_PAIR_HINT_EN = "Overnight booking not recorded. Check both codes, the start time, duration and itemized amounts."


@dataclass(frozen=True)
class WorkPair:
    codes: tuple[str, str]
    agent: str
    start: datetime
    minutes: int
    service: str
    amounts: tuple[int, int, int, int] | None


def parse_work_pair(message):
    text = (message.get("text") or "").strip()
    if not text or _NONBOOKING.search(text):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    head = _PAIR_CODES.fullmatch(lines[0])
    brief_lines = lines[:-1] if lines[-1].lower() == "hold" else lines
    statement = brief_lines[-1] if len(brief_lines) in (1, 2) else ""
    brief = _PAIR_BRIEF.fullmatch(statement)
    if not brief and (not head or len(lines) < 2 or not re.search(r"\b(?:OVN|overnight)\b", lines[1], _FLAGS)):
        if any(re.match(rf"Book\s+{_CODE}\s+(?:[&+]\s*)?{_CODE}\s+(?:OVN|overnight)\b", line, _FLAGS)
               for line in lines[:2]):
            raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
        return None
    amounts = None
    service = ""
    agent = ""
    if brief:
        first, second, hours, clock = brief.groups()
        if len(brief_lines) == 2:
            if len(lines[0]) > 64 or lines[0].startswith(("@", "/")):
                raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
            agent = lines[0]
    else:
        first, second = head.groups()
        term = _PAIR_SERVICE.fullmatch(lines[1])
        movement = re.fullmatch(r"(.+?)\s+send", lines[2], _FLAGS) if len(lines) >= 5 else None
        price = _PAIR_MONEY.fullmatch(lines[4]) if len(lines) >= 5 else None
        if not term or not movement or not price:
            raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
        if len(lines[3]) > 240:
            raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
        if len(lines) > 5 and not _pair_mentions_only(message):
            raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
        mode, hours, sessions = term.groups()
        clock = movement[1]
        amounts = tuple(int(field.replace(",", "")) for field in price.groups())
        if not amounts[0] or not amounts[1] or sum(amounts[:3]) != amounts[3]:
            raise OrderError("双编号过夜单的分项金额与合计需要核对。原有预约未变动。", "The amounts for the two codes do not add up to the total. Please check them. The existing booking is unchanged.")
        service = f"{mode.capitalize()} OVN {hours}H{sessions}S；送到{lines[3]}"
    codes = (first.upper(), second.upper())
    if codes[0] == codes[1] or int(hours) > 24:
        raise OrderError(_PAIR_HINT, _PAIR_HINT_EN)
    posted = datetime.fromtimestamp(message["date"], MYT)
    try:
        start = _hotel_clock(clock, duty_day(posted))
    except MorningFormatError as error:
        raise OrderError(_PAIR_HINT, _PAIR_HINT_EN) from error
    if 3 <= start.hour < 11:
        raise OrderError("双编号过夜单的开单时间须在 11:00 至 03:00 前。", "The booking for both codes must start between 11am and just before 3am.")
    if start.hour < 3:
        start += timedelta(days=1)
    if start + timedelta(hours=int(hours)) <= posted:
        raise OrderError("这个过夜时段已结束。请核对营业日与时间。", "This overnight booking has already ended. Check the business day and time.")
    return WorkPair(codes, agent, start, int(hours) * 60, service, amounts)


def _pair_mentions_only(message):
    lines = [s.strip() for s in _mention_text(message).splitlines() if s.strip()]
    return len(lines) >= 5 and all(re.fullmatch(r"(?:@[A-Za-z0-9_]+[\s,，]*)+", s) for s in lines[5:])


def _mention_text(message):
    # Telegram offsets are UTF-16 code units. Accept display names only where Telegram
    # actually marked a mention, never as an agent, guest or a booking instruction.
    raw = message["text"].encode("utf-16-le")
    for entity in sorted(message.get("entities", []), key=lambda e: e["offset"], reverse=True):
        if entity.get("type") in ("mention", "text_mention"):
            a, b = entity["offset"] * 2, (entity["offset"] + entity["length"]) * 2
            raw = raw[:a] + "@mention".encode("utf-16-le") + raw[b:]
    return raw.decode("utf-16-le")


_RETIME_ACTION = (r"(?:change(?:d)?|chg|move(?:d)?|reschedule(?:d)?)(?:\s+(?:time|arrival))?(?:\s+to)?\s+"
                  r"|(?:预约|預約)?(?:时间|時間)?(?:改到|改成|改为|改為|改时间到?|改時間到?|延到|延至|推迟到|推遲到)\s*")
_RETIME_REACH = r"(?:reach|arrive|到|到场|到場|到达|到達|送到)"
_RETIME_DAY = r"(?:(?P<next_day>次日)\s*)?(?:凌晨(?=\s*[0-9:.]+\s*am)\s*)?"
_RETIME_CHANGE = re.compile(rf"(?:{_RETIME_ACTION}){_RETIME_DAY}{_RESUME_CLOCK}(?:\s*(?:{_RETIME_REACH}|开始|開始))?(?:[ \t]+l)?", _FLAGS)
_RETIME_ARRIVAL = re.compile(rf"{_RETIME_DAY}{_RESUME_CLOCK}\s*{_RETIME_REACH}", _FLAGS)


_REVISION_PACKAGE = re.compile(
    rf"(?P<code>{_CODE})\s+{_DURATION}(?:\s*/?\s*(?P<sessions>[1-9]\d?)s)?\s+{_COMPACT_TIME}\s+{_WORK_PRICE_FIELD}", _FLAGS)
_CHANGE_PREFIX = re.compile(rf"^(?:{_RETIME_ACTION}|(?:换|換)(?:到|成)?\s*)", _FLAGS)
_NAMED_CHECKIN = re.compile(r"in\s+([A-Z0-9_-]+)\s+([1-9]\d?)h(?:[1-9]\d?s)?", _FLAGS)
_CHANGE_DURATION_PRICE = re.compile(rf"{_DURATION}[ \t]*{_WORK_PRICE_FIELD}", _FLAGS)
_CHANGE_TIME_CODE_PRICE = re.compile(rf"{_COMPACT_TIME}\s+(?P<code>{_CODE})\s+{_WORK_PRICE_FIELD}", _FLAGS)


def _booking_revision_fields(message, anchor, reply):
    text = (message.get("text") or message.get("caption") or "").strip()
    if not text or text.startswith("/"):
        return None
    if reply:
        prefix = _CHANGE_PREFIX.match(text)
        if not prefix:
            detailed = _sp_overnight_order(message, text)
            if (isinstance(detailed, WorkOvernight) and anchor["overnight"] and detailed.code == anchor["code"]
                    and _timestamp(detailed.start) == anchor["starts"]
                    and not message.get("quote") and _ARRIVAL_PACKAGE.match(text)):
                return detailed
            return None
        text = text[prefix.end():]
        package = _CHANGE_DURATION_PRICE.fullmatch(text)
        if package:
            amount = re.sub(r"^rm\s*|,", "", package["price"], flags=_FLAGS)
            if Decimal(amount) <= 0:
                return None
            start = datetime.fromtimestamp(anchor["starts"], MYT)
            return Order(anchor["code"], start, amount, duration_minutes(package), bool(anchor["overnight"]))
    if _NONBOOKING.search(text):
        return None
    if not reply:
        detailed = _sp_overnight_order(message, text)
        if detailed:
            return detailed
        joint = _joint_outcall(text, message["date"])
        if joint and joint.hours:
            codes, shares = zip(*joint.shares)
            service = f"Outcall OVN {joint.hours}H" + (f" {joint.sessions}S" if joint.sessions else "")
            if joint.venue:
                service += "；" + joint.venue
            return WorkPair(codes,"",joint.start,joint.hours*60,service,(*shares,joint.fee,sum(shares)+joint.fee))
    lines = text.splitlines()
    heading = _COMPACT_DAY.fullmatch(lines[0].strip())
    if heading:
        lines = lines[1:]
    body = " ".join(line.strip() for line in lines)
    if reply:
        repeated = _CHANGE_TIME_CODE_PRICE.fullmatch(body)
        if repeated:
            if repeated["code"].upper() != anchor["code"]:
                return None
            day = duty_day(datetime.fromtimestamp(anchor["starts"], MYT))
            start = _hotel_clock(repeated["clock"], day)
            if 3 <= start.hour < 11:
                return None
            if start.hour < 3:
                start += timedelta(days=1)
            amount = re.sub(r"^rm\s*|,", "", repeated["price"], flags=_FLAGS)
            if Decimal(amount) <= 0:
                return None
            return Order(anchor["code"], start, amount, None, bool(anchor["overnight"]))
        body = anchor["code"] + " " + body
    package = _REVISION_PACKAGE.fullmatch(body)
    when = datetime.fromtimestamp(message["date"], MYT)
    if package:
        day = duty_day(datetime.fromtimestamp(anchor["starts"],MYT))
        if heading:
            d,m,y = heading.groups()
            day = date(int(y or day.year),int(m),int(d))
        start = _hotel_clock(package["clock"],day)
        if 3 <= start.hour < 11:
            return None
        if start.hour < 3:
            start += timedelta(days=1)
        amount = re.sub(r"^rm\s*|,", "", package["price"], flags=_FLAGS)
        if Decimal(amount) <= 0:
            return None
        minutes = duration_minutes(package)
        if package["sessions"] and anchor["overnight"] and minutes % 60 == 0 and Decimal(amount)==int(Decimal(amount)):
            return WorkOvernight(package["code"].upper(),"未注明",start,minutes,
                                 f"OVN {minutes//60}H{package['sessions']}S",int(Decimal(amount)),0)
        return Order(package["code"].upper(), start, amount, minutes, bool(anchor["overnight"]))
    if heading:
        return None
    if not reply:
        menu = _menu_booking(text, message["date"])
        if menu and not anchor["overnight"]:
            return menu
        shared = _shared_room_slot(text, anchor["code"], message["date"])
        if shared:
            return shared
    line = _ordinary_work_line(text, posted=message["date"]) if not reply else body
    parsed = parse_order(line, when, allow_past=True) if line else None
    if parsed is None:
        normalized = _room_booking_fields(body,anchor["code"])
        parsed = parse_order(normalized, when) if normalized else None
    return parsed


def _retime_clock(message):
    text = message.get("text") or ""
    if not text or len(text) > 400:
        return None
    text = _mention_text(message).strip().rstrip(".!。！").strip()
    text = re.sub(r"^(?:@[A-Za-z0-9_]+[\s,，]+)+", "", text)
    match = _RETIME_CHANGE.fullmatch(text) or _RETIME_ARRIVAL.fullmatch(text)
    if match:
        day = duty_day(datetime.fromtimestamp(message["date"], MYT))
        instant = _resume_clock(match["clock"], day)
        if instant and instant.hour != 3 and (not match["next_day"] or instant.date() > day):
            return instant.time()


# Read a morning duty message from the configured group.

_MORNING_HEADER = re.compile(
    r"(?:(?:今日|今天)?上班名单|today['’]s working list)[ \t]*(?:[:：]|\r?\n|$)",
    re.IGNORECASE | re.ASCII,
)
_SEPARATOR = re.compile(r"[\s,，、]+")


class MorningFormatError(ValueError):
    def __init__(self, message, day=None):
        super().__init__(message)
        self.day = day


def parse_morning(text, known_code) -> list[str] | None:
    """Return complete, validated roster, or None for an unrelated message."""
    if not text:
        return None
    text = text.strip()
    header = _MORNING_HEADER.match(text)
    if not header:
        return None
    body = text[header.end():].strip()
    if body in {"休息", "无人上班"}:
        return []
    if not body:
        raise MorningFormatError("上班名单缺少编号。如当天全员休息，请写「上班名单：无人上班」。")
    tokens = _SEPARATOR.split(body)
    if body.endswith(("?", "？")) and not any(
        valid_code(token) and known_code(token.upper()) for token in tokens
    ):
        return None
    codes = []
    for token in tokens:
        if not valid_code(token):
            raise MorningFormatError("名单中请只写完整的工作编号，用空格、逗号、顿号或换行分隔。")
        code = token.upper()
        if not known_code(code):
            raise MorningFormatError(f"编号 {code} 还没绑定工作群，请先核对。")
        codes.append(code)
    return list(dict.fromkeys(codes))


@dataclass(frozen=True)
class HotelRoster:
    day: date
    windows: dict[str, tuple[datetime, datetime]]
    overnight: dict[str, tuple[str, bool]] | None = None


_HOTEL = re.compile(r"(?:🏩\s*)?GRAND\s+JADE\s+CIQ\s+HOTEL", re.I)
_DAY = re.compile(r"(?:📅\s*)?(\d{1,2})\s*/\s*(\d{1,2})\s*/\s*(\d{4})")
_DIVIDER = re.compile(r"={3,}")
_MAIN_HEADING = re.compile(r"⭐(?:\s*⭐){2,}")
_LATE_HEADING = re.compile(r"(?:🕰\s*)?LATE\s+START\s+WORK(?:\s*🕰)?", re.I)
_ROW = re.compile(
    r"(?P<code>[A-Z0-9][A-Z0-9_-]{0,31})\s*(?P<flags>(?:[🇦-🇿]{2}\s*)+)"
    r"(?:-|➖|–|—)\s*(?P<details>.+)", re.ASCII | re.I,
)
_OUT_STATUS = re.compile(r"^OUT(?:\s|[!！‼❗️])*\Z", re.I)
_AWAY = re.compile(r"❌|📴|🈵|(?<![A-Z])(?:OFF(?:\s*DAY)?|FULL)(?![A-Z])", re.I)
_NO_OVERNIGHT = re.compile(r"😪|(?<![A-Z])NO\s+(?:OVN|OVERNIGHT)(?=\s*(?:$|[/,;|，；、⭐]|RM\s*\d))", re.I)
_CLOCK = re.compile(r"(\d{1,2})(?:[.:](\d{2}))?\s*([ap]m)?", re.ASCII | re.I)


def _hotel_clock(text, day):
    match = _CLOCK.fullmatch(re.sub(r"^(\d{1,2})(\d{2})(\s*[ap]m)$", r"\1:\2\3", text.strip(), flags=re.I))
    if not match:
        raise MorningFormatError("请核对酒店名单中的开工或营业时间。", day)
    hour, minute, period = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if period:
        if not 1 <= hour <= 12:
            raise MorningFormatError("名单上的 12 小时制时间无效。", day)
        hour = hour % 12 + (12 if period.lower() == "pm" else 0)
    elif match[2] is None or hour > 23:
        raise MorningFormatError("请写明 AM/PM 或使用 24 小时制。", day)
    if minute >= 60:
        raise MorningFormatError("名单上的分钟数无效。", day)
    return datetime.combine(day, time(hour, minute), MYT)


def parse_hotel(text: str) -> HotelRoster | None:
    """Parse a dated Grand Jade roster and its separate late-start overrides."""
    if not text:
        return None
    lines = [clean for line in text.splitlines() if (clean := line.replace("\ufe0f", "").strip())]
    if not any(_HOTEL.fullmatch(line) for line in lines):
        return None
    headings = [i for i, line in enumerate(lines) if _MAIN_HEADING.fullmatch(line)]
    # Group members also post hotel photos and hours. Only roster-shaped messages
    # can replace or invalidate a day, even when a date and hours are present.
    has_divider = any(_DIVIDER.fullmatch(line) for line in lines)
    has_rows = any(_ROW.fullmatch(line) for line in lines)
    if sum((bool(headings), has_divider, has_rows)) < 2:
        return None

    date_fields = [m.groups() for line in lines if (m := _DAY.fullmatch(line))]
    if len(date_fields) != 1:
        raise MorningFormatError("酒店名单需要一个明确的日期，例如 26/12/2026。")
    day_num, month, year = map(int, date_fields[0])
    try:
        day = date(year, month, day_num)
    except ValueError as exc:
        raise MorningFormatError("酒店名单上的日期无效。") from exc

    hours = [line[1:] for line in lines if line.startswith("⏰")]
    parts = re.split(r"[-➖–—]", hours[0]) if len(hours) == 1 else []
    if len(parts) != 2:
        raise MorningFormatError("请核对酒店营业时间的起止两端。", day)
    opens, closes = (_hotel_clock(part, day) for part in parts)
    if closes == opens:
        raise MorningFormatError("营业开始与结束时间相同，请核对。", day)
    if closes < opens:
        try:
            closes += timedelta(days=1)
        except OverflowError as exc:
            raise MorningFormatError("酒店营业结束日期无效。", day) from exc

    if len(headings) != 1:
        raise MorningFormatError("请核对星号下方的完整工作编号名单。", day)
    main_start = headings[0] + 1
    main_end = next((i for i in range(main_start, len(lines)) if _DIVIDER.fullmatch(lines[i])), None)
    if main_end is None or main_end == main_start:
        raise MorningFormatError("主名单为空或缺少结尾分隔线。", day)
    windows = {}
    overnight = {}
    excluded = set()
    for line in lines[main_start:main_end]:
        row = _ROW.fullmatch(line)
        if not row:
            raise MorningFormatError("主名单有一行无法识别，请核对编号、国旗和分隔符。", day)
        code = row["code"].upper()
        if code in windows:
            raise MorningFormatError(f"主名单编号 {code} 重复，请核对。", day)
        windows[code] = (opens, closes)
        overnight[code] = ("".join(row["flags"].split()), not _NO_OVERNIGHT.search(row["details"]))
        if _OUT_STATUS.fullmatch(row["details"]) or _AWAY.search(row["details"]):
            excluded.add(code)

    late = [i for i in range(main_end + 1, len(lines)) if _LATE_HEADING.fullmatch(lines[i])]
    if len(late) > 1:
        raise MorningFormatError("晚开工名单重复，请核对。", day)
    if late:
        seen_late = set()
        for line in lines[late[0] + 1:]:
            if _DIVIDER.fullmatch(line):
                break
            row = _ROW.fullmatch(line)
            if not row:
                raise MorningFormatError("晚开工行格式有误，请核对编号及时间。", day)
            code = row["code"].upper()
            if _OUT_STATUS.fullmatch(row["details"]):
                if code in windows:
                    excluded.add(code)
                continue
            if code not in windows or code in seen_late:
                raise MorningFormatError(f"晚开工编号 {code} 与主名单不符或重复。", day)
            seen_late.add(code)
            if _AWAY.search(row["details"]):
                excluded.add(code)
                continue
            starts = _hotel_clock(row["details"], day)
            if starts < opens and closes.date() > day:
                starts += timedelta(days=1)
            if not opens <= starts < closes:
                raise MorningFormatError(f"{code} 的开工时间不在营业时段内。", day)
            windows[code] = (starts, closes)

    for code in excluded:
        del windows[code]
        del overnight[code]
    return HotelRoster(day, windows, overnight)


# SQLite appointment ledger. All intervals use absolute, half-open timestamps.

_LEDGER_MYT = timezone(timedelta(hours=8))
OCCUPIED = "('held', 'sending', 'sent', 'uncertain')"
OVERLAPS_BOOKING = f"state IN {OCCUPIED} AND starts < ? AND ends > ?"
OVERNIGHT_LEAD_SECONDS = 15 * 60
CHECKIN_GRACE_SECONDS = 15 * 60
WAIT_REPLY_SECONDS = 15 * 60
WAIT_QUESTION = "Should we keep waiting for the customer? Reply “wait” to keep waiting or “cc” to cancel."
IS_OVERNIGHT_BOOKING = """(
    EXISTS (SELECT 1 FROM ovn_booking_tags t WHERE t.booking_id=b.id)
    OR EXISTS (SELECT 1 FROM ovn_order_members m WHERE m.booking_id=b.id)
    OR EXISTS (SELECT 1 FROM pending_ovn_pair_members p WHERE p.booking_id=b.id)
)"""


def duty_day(instant: datetime) -> date:
    """The local duty day begins at 03:00 Malaysia time."""
    if instant.utcoffset() is None:
        raise ValueError("值班时间必须包括时区")
    return (instant.astimezone(_LEDGER_MYT) - timedelta(hours=3)).date()


@dataclass(frozen=True)
class Booking:
    id: int
    source_chat: int
    source_message: int
    code: str
    start: datetime
    end: datetime
    amount: str
    target_chat: int
    state: str
    target_message: int | None


@dataclass(frozen=True)
class Result:
    status: str
    booking: Booking | None = None


@dataclass(frozen=True)
class WorkerSchedule:
    status: str
    slots: tuple[tuple[str, int, int], ...]
    ended_at: int | None
    flags: str | None = None


@dataclass(frozen=True)
class OvernightOrder:
    start: int
    end: int
    agent: str
    origin: str
    codes: tuple[str, ...]
    service: str
    base: Decimal | None
    supplement: Decimal | None
    total: Decimal | None
    status: str
    code_flags: tuple[str | None, ...] = ()
    member_slots: tuple[tuple[int, int], ...] = ()
    slot_label: str = ""


def _code(value):
    value = value.strip().upper()
    if not value:
        raise ValueError("需要工作编号")
    return value


def _timestamp(value):
    if value.utcoffset() is None:
        raise ValueError("预约时间必须包括时区")
    return int(value.timestamp())


def _duration(value):
    if value is None:
        return 0
    if type(value) is not int or value < 0:
        raise ValueError("时长必须是非负整数分钟")
    return value


def _booking(row):
    if row is None:
        return None
    return Booking(
        id=row["id"],
        source_chat=row["source_chat"],
        source_message=row["source_message"],
        code=row["code"],
        start=datetime.fromtimestamp(row["starts"], _LEDGER_MYT),
        end=datetime.fromtimestamp(row["ends"], _LEDGER_MYT),
        amount=row["amount"],
        target_chat=row["target_chat"],
        state=row["state"],
        target_message=row["target_message"],
    )


def _schedule_occupied(bookings, pauses, trips=()):
    """Prioritize actual appointments over pauses, keeping adjacent jobs distinct."""
    events = []
    for row in bookings:
        kind = "overnight" if row["overnight"] else "booked"
        checked = row["working_from"]
        if checked is not None and checked < row["ends"]:
            if row["starts"] < checked:
                events.extend(((row["starts"], 1, kind), (checked, -1, kind)))
            events.extend(((max(row["starts"], checked), 1, "working"), (row["ends"], -1, "working")))
        else:
            events.extend(((row["starts"], 1, kind), (row["ends"], -1, kind)))
    for start, end in pauses:
        if start < end:
            events.extend(((start, 1, "pause"), (end, -1, "pause")))
    for start, end, label in trips:
        if start < end:
            events.extend(((start, 1, label), (end, -1, label)))
    counts = dict.fromkeys(("working", "overnight", "booked", "travelling", "travel", "pause", "mirror"), 0)
    active_from = kind = None
    for stamp, change, label in sorted(events):
        counts[label] += change
        next_kind = next((name for name, count in counts.items() if count), None)
        if next_kind != kind:
            if kind and active_from < stamp:
                yield kind, active_from, stamp
            active_from, kind = stamp, next_kind


@dataclass(frozen=True)
class JointOutcall:
    start: datetime
    shares: tuple[tuple[str, int], ...]
    fee: int
    hours: int
    venue: str

    sessions: int = 0

    @property
    def signature(self):
        return json.dumps([_timestamp(self.start), self.shares, self.fee], separators=(",", ":"))


_JOINT_HOURS = re.compile(r"(?:ovn|overnight|过夜|過夜)\s*(6|8|12)\s*(?:hours?|hrs?|h|jam|小时|小時)", _FLAGS)


_JOINT_DURATION = re.compile(r"(6|8|12)\s*(?:hours?|hrs?|h|jam|小时|小時)", _FLAGS)


def _crosses_duty_close(start, hours):
    closing = datetime.combine(duty_day(start)+timedelta(days=1),time(3),MYT)
    return start < closing < start+timedelta(hours=hours)


# Recognize independent booking fields before assigning a meaning to leftover numbers.
_FIELD_CLOCK = re.compile(rf"(?<![\w.:]){_WORK_CLOCK_FIELD}(?![\w.:])", _FLAGS)
_FIELD_TERM = re.compile(r"(?<![\w.])(?P<hours>\d{1,2}(?:\.\d{1,2})?)\s*(?:hours?|hrs?|h|jam|小时|小時)"
                         r"(?:\s*(?P<sessions>[1-9]\d?)\s*s)?(?!\w)", _FLAGS)
_FIELD_RM = r"(?:\d{1,3}(?:,\d{3})+|\d{1,7})"
_FIELD_PRICE = rf"(?:rm\s*)?(?P<rm>{_FIELD_RM})"
_FIELD_DIVIDER = r"(?:\s*[-=:–—]\s*|\s+)"
_FIELD_SHARE = re.compile(rf"(?P<code>{_CODE}){_FIELD_DIVIDER}{_FIELD_PRICE}", _FLAGS)
_FIELD_FEE = re.compile(rf"(?:drive[r]?\s*fee|(?:transport|car)\s*fee|车费|車費){_FIELD_DIVIDER}{_FIELD_PRICE}", _FLAGS)
_FIELD_TOTAL = re.compile(rf"(?:total|总计|合计|總計|合計){_FIELD_DIVIDER}{_FIELD_PRICE}", _FLAGS)
_FIELD_CODES = re.compile(rf"{_CODE}(?:\s*[,，+&、/]\s*{_CODE}){{1,7}}", _FLAGS)
_FIELD_SPLIT = re.compile(rf"(?:RM\s*)?{_FIELD_RM}(?:\s*\+\s*(?:RM\s*)?{_FIELD_RM})+\s*=\s*(?:RM\s*)?{_FIELD_RM}", _FLAGS)
_FIELD_DATE = re.compile(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?(?:\s*(?:星期|周)[一二三四五六日天])?")
_FIELD_MODE = re.compile(r"(?<!\w)(?:overnight|outcall|ovn|oc|reach|arrive)(?!\w)|过夜|過夜", _FLAGS)


def _booking_time_fields(lines):
    clocks, terms, rest = set(), set(), []
    for line in lines:
        clocks.update(re.sub(r"\s+", "", m["clock"]).lower() for m in _FIELD_CLOCK.finditer(line))
        terms.update((Decimal(m["hours"]),int(m["sessions"] or 0)) for m in _FIELD_TERM.finditer(line))
        line = _FIELD_TERM.sub(" ", _FIELD_CLOCK.sub(" ", line)).strip()
        if line:
            rest.append(line)
    return clocks, terms, rest


def _joint_package_outcall(lines, posted):
    # A Chinese arrival clock without AM/PM can be resolved only if exactly
    # one reading permits the stated overnight to cross the business close.
    zh_clock = re.compile(r"^(\d{1,2})\s*[点點](?:\s*(半|[0-5]?\d)\s*分?)?\s*(?:到|抵达|抵達)?$")
    local_clocks = [m for line in lines if (m := zh_clock.fullmatch(line))]
    if local_clocks:
        if len(local_clocks) != 1:
            return None
        lines = [line for line in lines if not zh_clock.fullmatch(line)]
    clocks, terms, rest = _booking_time_fields(lines)
    if len(clocks)+len(local_clocks)!=1 or not terms:
        return None
    hours = {h for h,_ in terms}
    sessions = {s for _,s in terms if s}
    if len(hours)!=1 or len(sessions)>1 or not hours <= {6,8,12}:
        return None
    hours = int(hours.pop())
    day = duty_day(datetime.fromtimestamp(posted, MYT))
    dates, venues, fees, totals, shares = [], [], [], [], {}
    groups, splits = [], []
    explicit_ovn = any(re.search(r"\b(?:ovn|overnight)\b|过夜|過夜", line, _FLAGS) for line in lines)
    for line in rest:
        line = _FIELD_MODE.sub(" ", line).strip(" \t-–—:")
        if not line:
            continue
        stamp = _FIELD_DATE.fullmatch(line)
        fee, total = _FIELD_FEE.fullmatch(line), _FIELD_TOTAL.fullmatch(line)
        share = _FIELD_SHARE.fullmatch(line)
        if stamp:
            dates.append(stamp)
        elif fee or total:
            (fees if fee else totals).append(int((fee or total)["rm"].replace(",", "")))
        elif _FIELD_SPLIT.fullmatch(line):
            splits.append([int(v.replace(",", "")) for v in re.findall(_FIELD_RM, line)])
        elif _FIELD_CODES.fullmatch(line):
            groups.append(re.split(r"\s*[,，+&、/]\s*", line.upper()))
        elif explicit_ovn and re.fullmatch(r"(?:\d{2,4}|MM)", line, _FLAGS):
            groups.append([line.upper()])
        elif share:
            code = share["code"].upper()
            if code in shares:
                return None
            shares[code] = int(share["rm"].replace(",", ""))
        else:
            venue = re.sub(r"^(?:location|venue|地址|地点|地點)\s*[:：]\s*", "", line, flags=_FLAGS)
            if (len(venue)>160 or not any(c.isalpha() for c in venue) or
                    re.search(r"\b(?:cc|hold|tomorrow|yesterday|no|instead|change|how|much)\b|明天|明晚|改|暂|暫|待定",venue,_FLAGS)):
                return None
            venues.append(venue)
    if groups or splits:
        if shares or len(groups)!=1 or len(splits)!=1:
            return None
        codes, amounts = groups[0], splits[0]
        if len(codes)!=len(set(codes)) or len(amounts)!=len(codes)+2:
            return None
        shares = dict(zip(codes, amounts[:-2]))
        fees.append(amounts[-2])
        totals.append(amounts[-1])
    if (not (1 if explicit_ovn else 2)<=len(shares)<=8 or not all(shares.values()) or len(dates)>1 or len(venues)!=1
            or len(set(fees))!=1 or (totals and set(totals)!={sum(shares.values())+fees[0]})):
        return None
    try:
        if dates:
            d, m, y = dates[0].groups()
            year = int(y) + (2000 if len(y)==2 else 0) if y else day.year + (day.month==12 and int(m)==1) - (day.month==1 and int(m)==12)
            day = date(year,int(m),int(d))
        if local_clocks:
            h, m = local_clocks[0].groups()
            h, m = int(h), 30 if m=="半" else int(m or 0)
            if h>23:
                return None
            candidates = [h%12,h%12+12] if 1<=h<=12 else [h]
            possible = [datetime.combine(day+timedelta(days=v<3),time(v,m),MYT)
                        for v in candidates if v>=11 or v<3]
            possible = [v for v in possible if _crosses_duty_close(v,hours)]
            if len(possible)!=1:
                return None
            start = possible[0]
        else:
            clock = re.sub(r"^(\d{1,2})(\d{2})(?=[ap]m)", r"\1:\2", clocks.pop())
            start = _hotel_clock(clock, day)
            if start.hour<3:
                start += timedelta(days=1)
    except (ValueError, MorningFormatError):
        return None
    if 3<=start.hour<11 or not _crosses_duty_close(start,hours):
        return None
    return JointOutcall(start,tuple(sorted(shares.items())),fees[0],hours,venues[0],next(iter(sessions),0))


_SHARED_ROOM_ORDER = re.compile(
    rf"(?P<first>{_CODE})\s+(?P<second>{_CODE})\s+3p\s+(?:rm\s*)?(?P<total>[1-9]\d*)"
    rf"\s+(?P<term>{_DURATION})\s+{_COMPACT_TIME}", _FLAGS)


def _shared_room_slot(text, code, posted):
    fields = _SHARED_ROOM_ORDER.fullmatch(text.strip())
    if not fields:
        return None
    codes = {fields["first"].upper(), fields["second"].upper()}
    if code not in codes or len(codes) != 2:
        return None
    # Each numbered room confirms its own participant. The price is for the whole order.
    order = parse_order(f"{code} {fields['clock']} {fields['total']} {fields['term']}",
                        datetime.fromtimestamp(posted, MYT))
    return Order(code, order.start, "", order.minutes)


def _room_booking_fields(body, code):
    """Resolve a short ordinary order in any field order using its bound room as the worker anchor."""
    if len(body)>240 or _NONBOOKING.search(body) or _REVIEW_QUESTION.search(body):
        return None
    lines = [line.strip() for line in unicodedata.normalize("NFKC",body).splitlines() if line.strip()]
    clocks, terms, rest = _booking_time_fields(lines)
    if len(clocks)!=1 or len(terms)>1:
        return None
    residue = " ".join(rest).strip()
    anchor = re.compile(rf"(?<![\w]){re.escape(code)}(?![\w])",_FLAGS)
    if len(anchor.findall(residue))!=1:
        return None
    amount = re.fullmatch(_FIELD_PRICE,anchor.sub(" ",residue).strip(),_FLAGS)
    if not amount or not int(amount["rm"].replace(",", "")):
        return None
    hours = next(iter(terms))[0] if terms else 1
    if not 0<hours<6:
        return None
    return f"{code} {clocks.pop()} {amount['rm'].replace(',', '')} {hours}h"


def _joint_outcall(text, posted):
    """Dated multi-worker arrival with a price per worker and one shared transport fee."""
    if not posted or len(text) > 1300 or _NONBOOKING.search(text):
        return None
    lines = [s.strip() for s in text.splitlines() if s.strip()]
    if len(lines) < 4:
        return None
    fields = _joint_package_outcall([unicodedata.normalize("NFKC", line) for line in lines], posted)
    if fields:
        return fields
    date_text = re.sub(r"\s*(?:星期|周)[一二三四五六日天]$", "", lines[0])
    heading = _COMPACT_DAY.fullmatch(date_text)
    codes = re.split(r"[\s+/、]+", lines[1].upper())
    if not heading or not 2 <= len(codes) <= 8 or len(set(codes)) != len(codes) or not all(valid_code(c) for c in codes):
        return None
    terms = []
    unlabelled = []
    rest = []
    for line in lines[2:]:
        terms.extend(int(m[1]) for m in _JOINT_HOURS.finditer(line))
        line = _JOINT_HOURS.sub("", line).strip()
        if line.lower().startswith(("outcall","oc ")) or _JOINT_DURATION.fullmatch(line):
            unlabelled.extend(int(m[1]) for m in _JOINT_DURATION.finditer(line))
            line = _JOINT_DURATION.sub("",line).strip()
        if line:
            rest.append(line)
    if len(rest) < 2 or len(set(terms)) > 1:
        return None
    timing = re.fullmatch(rf"(?:outcall|oc)\s+{_WORK_CLOCK_FIELD}\s*(?:到|reach|arrive)(?:[，,]\s*地址确定了在让你知道)?", rest[0], _FLAGS)
    price = re.fullmatch(r"(?:rm\s*)?(\d{1,6}(?:\s*\+\s*\d{1,6})+)(?:\s*=\s*(\d{1,8}))?", rest[1], _FLAGS)
    if not timing or not price:
        return None
    parts = [int(x) for x in price[1].split("+")]
    if len(parts) != len(codes)+1 or not all(parts[:-1]) or (price[2] and int(price[2]) != sum(parts)):
        return None
    tail = [s for s in rest[2:] if not re.fullmatch(r"(?:[\w.-]+\s+)?@\w+(?:\s+[\w.-]+)?", s)]
    if len(tail) > 1 or (tail and (len(tail[0])>160 or re.search(r"\b(?:ovn|overnight|\d+\s*(?:h|hrs?|hours?))\b|过夜|小時|小时|改|取消", tail[0], _FLAGS))):
        return None
    posted_day = duty_day(datetime.fromtimestamp(posted, MYT))
    d, m, y = heading.groups()
    year = int(y) if y else posted_day.year + (posted_day.month==12 and int(m)==1) - (posted_day.month==1 and int(m)==12)
    try:
        day = date(year,int(m),int(d))
        start = _hotel_clock(timing["clock"],day)
    except (ValueError, MorningFormatError):
        return None
    if start.hour < 3:
        start += timedelta(days=1)
    if 3 <= start.hour < 11:
        return None
    if unlabelled:
        if len(set(terms+unlabelled))!=1 or not _crosses_duty_close(start,unlabelled[0]):
            return None
        terms.extend(unlabelled)
    return JointOutcall(start,tuple(sorted(zip(codes,parts[:-1]))),parts[-1],next(iter(terms),0),tail[0] if tail else "")


def _overnight_match_fields(order):
    """Original booking fields only; a work-group time correction does not change its source."""
    codes = order.codes if isinstance(order, WorkPair) else (order.code,)
    price_split = None
    if isinstance(order, Order):
        if not order.overnight or not order.minutes:
            return None
        total, service = order.amount, ""
    elif isinstance(order, WorkOvernight):
        total, service = order.base + order.supplement, order.service
        if order.supplement:
            price_split = f"{order.base}+{order.supplement}"
    else:
        total, service = order.amounts[-1] if order.amounts else None, order.service
        if order.amounts:
            shares = sorted(zip(order.codes, order.amounts[:2], strict=True))
            price_split = "+".join(str(price) for _, price in shares) + f"+{order.amounts[2]}"
    package, _, detail = service.partition("；")
    sessions = re.search(r"([0-9]+)s\b", package, _FLAGS)
    mode = None
    if "incall" in package.lower() or detail.startswith("进场"):
        mode = "in"
    elif "outcall" in package.lower() or detail.startswith(("送到", "外出", "客人自接")):
        mode = "out"
    venue = detail.split("；", 1)[0].removeprefix("送到").removeprefix("外出").strip()
    if venue in ("进场", "客人自接"):
        venue = ""
    # Match rendered names without case/spacing differences. Missing detail is unknown.
    venue = " ".join(venue.casefold().split()) or None
    amount = format(Decimal(str(total)), "f") if total is not None else None
    if amount and "." in amount:
        amount = amount.rstrip("0").rstrip(".")
    return (duty_day(order.start).isoformat(), ",".join(sorted(codes)), _timestamp(order.start),
            order.minutes, amount, mode, venue, sessions[1] if sessions else None, price_split)


_CHECKIN_SCOPE_FILE = Path("/etc/secrets/checkin-history.json")
_NUMERIC_WORK_START = re.compile(r"([1-9]\d?)\s*/\s*([1-9]\d{2,3})(?:\s*/?\s*tf)?", _FLAGS)


def _load_numeric_checkin_scopes(path):
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rows, list):
            raise ValueError
        scopes = set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"code", "chat", "sender"}
                    or not re.fullmatch(r"[0-9]{1,6}", str(row["code"]))
                    or not re.fullmatch(r"-[1-9][0-9]{0,18}", str(row["chat"]))
                    or not re.fullmatch(r"[1-9][0-9]{0,18}", str(row["sender"]))):
                raise ValueError
            scopes.add((str(row["code"]), int(row["chat"]), int(row["sender"])))
        return scopes
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        logging.warning("无法读取纯数字签到的私有配置，已暂停此格式。")
        return set()


class Ledger:
    def __init__(self, path):
        self._lock = threading.RLock()
        self.shift_translator = None
        self.numeric_checkin_scopes = _load_numeric_checkin_scopes(_CHECKIN_SCOPE_FILE)
        self.availability_changed = threading.Event()
        self._closing = False
        self._stop_board_worker = None
        self._db = sqlite3.connect(
            path, isolation_level=None, timeout=15, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS live_availability (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL, command_mid INTEGER NOT NULL,
                kind TEXT NOT NULL, duration TEXT NOT NULL, pages TEXT NOT NULL,
                private INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,topic,kind)
            );
            CREATE TABLE IF NOT EXISTS availability_board_history (
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, topic INTEGER NOT NULL, kind TEXT NOT NULL,
                command_mid INTEGER NOT NULL, duration TEXT NOT NULL, page_no INTEGER NOT NULL, action TEXT NOT NULL,
                mid INTEGER, stamp INTEGER NOT NULL, before_pages TEXT NOT NULL, proposed_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', confirmed_at INTEGER, after_pages TEXT
            );
            CREATE INDEX IF NOT EXISTS board_pending_edits ON availability_board_history(chat,topic,kind,command_mid)
                WHERE action='edit' AND status='pending';
            CREATE TABLE IF NOT EXISTS availability_board_changes (
                event INTEGER NOT NULL REFERENCES availability_board_history(id), code TEXT NOT NULL,
                old_state TEXT, new_state TEXT, PRIMARY KEY(event,code)
            );
            CREATE INDEX IF NOT EXISTS board_code_history ON availability_board_changes(code,event);
            CREATE TABLE IF NOT EXISTS sources (chat INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS source_topics (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL CHECK(topic > 0),
                PRIMARY KEY(chat, topic)
            );
            CREATE TABLE IF NOT EXISTS routes (
                code TEXT PRIMARY KEY, target INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS board_sync_failures (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL, kind TEXT NOT NULL, command_mid INTEGER NOT NULL,
                attempts INTEGER NOT NULL, warned INTEGER NOT NULL, PRIMARY KEY(chat,topic,kind)
            );
            CREATE TABLE IF NOT EXISTS booking_intake (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, posted INTEGER NOT NULL,
                revision INTEGER NOT NULL, day TEXT NOT NULL, code TEXT NOT NULL, source TEXT NOT NULL,
                body TEXT NOT NULL, reply_mid INTEGER, status TEXT NOT NULL DEFAULT 'seen', notice INTEGER NOT NULL DEFAULT 0,
                retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS intake_due ON booking_intake(day,status,notice,retry_at);
            CREATE TABLE IF NOT EXISTS room_dispatches (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, code TEXT NOT NULL,
                sender INTEGER NOT NULL, posted INTEGER NOT NULL, day TEXT NOT NULL, expires INTEGER NOT NULL,
                fields TEXT NOT NULL, booking_id INTEGER, closed INTEGER NOT NULL DEFAULT 0,
                prompt INTEGER, retry_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS room_dispatch_parts (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, root INTEGER NOT NULL, revision INTEGER NOT NULL, seq INTEGER NOT NULL,
                fields TEXT NOT NULL, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS room_number_questions (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, posted INTEGER NOT NULL,
                order_mid INTEGER, booking_id INTEGER, PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS room_number_recent ON room_number_questions(chat,topic,posted);
            CREATE TABLE IF NOT EXISTS room_number_answers (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, question_mid INTEGER,
                order_mid INTEGER, booking_id INTEGER, room TEXT NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS room_number_by_question ON room_number_answers(chat,question_mid);
            CREATE INDEX IF NOT EXISTS room_dispatch_pending ON room_dispatches(chat,topic,closed,expires);
            CREATE TABLE IF NOT EXISTS dispatch_questions (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, code TEXT NOT NULL,
                posted INTEGER NOT NULL, expires INTEGER NOT NULL, venue TEXT, hours INTEGER, base INTEGER, fee INTEGER,
                question TEXT NOT NULL, prompt INTEGER, retry_at INTEGER NOT NULL DEFAULT 0,
                last_mid INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS worker_checkin_aliases (
                chat INTEGER NOT NULL, code TEXT NOT NULL, sender INTEGER NOT NULL, phrase TEXT NOT NULL,
                learned_mid INTEGER NOT NULL, bare_ok INTEGER NOT NULL, PRIMARY KEY(chat,code,sender,phrase)
            );
            CREATE TABLE IF NOT EXISTS worker_checkin_prompts (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, code TEXT NOT NULL, topic INTEGER NOT NULL,
                sender INTEGER NOT NULL, phrase TEXT NOT NULL, signal TEXT NOT NULL, posted INTEGER NOT NULL,
                original_ref INTEGER, checked_out INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS checkin_prompts_time ON worker_checkin_prompts(posted);
            CREATE TABLE IF NOT EXISTS work_order_reviews (
                id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, message_id INTEGER NOT NULL,
                day TEXT NOT NULL, posted INTEGER NOT NULL, group_code TEXT NOT NULL,
                foreign_code TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
                UNIQUE(chat, message_id)
            );
            CREATE TABLE IF NOT EXISTS review_visit_signals (
                case_id INTEGER PRIMARY KEY, sender INTEGER NOT NULL, topic INTEGER NOT NULL,
                job TEXT, amount TEXT, checkout_mid INTEGER
            );
            CREATE INDEX IF NOT EXISTS review_visit_checkout ON review_visit_signals(checkout_mid)
                WHERE checkout_mid IS NOT NULL;
            CREATE INDEX IF NOT EXISTS work_reviews_day ON work_order_reviews(day,closed);
            CREATE TABLE IF NOT EXISTS work_review_alerts (
                case_id INTEGER PRIMARY KEY, topic INTEGER, retry_at INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS work_review_alerts_due ON work_review_alerts(sent,retry_at);
            CREATE VIEW IF NOT EXISTS pending_work_order_reviews AS
                SELECT r.* FROM work_order_reviews r WHERE r.closed=0
                AND NOT EXISTS (
                    SELECT 1 FROM work_ovn_receipts p JOIN bookings b ON b.id=p.booking_id
                    WHERE p.chat=r.chat AND p.message_id=r.message_id
                      AND b.code=r.group_code AND b.target_chat=r.chat)
                AND NOT EXISTS (
                    SELECT 1 FROM bookings b WHERE b.source_chat=r.chat AND b.source_message=r.message_id
                      AND b.code=r.group_code AND b.target_chat=r.chat);
            CREATE TABLE IF NOT EXISTS duty_days (day TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS duty_members (
                day TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(day, code)
            );
            CREATE TABLE IF NOT EXISTS duty_windows (
                day TEXT NOT NULL, code TEXT NOT NULL, starts INTEGER NOT NULL,
                ends INTEGER NOT NULL CHECK(ends > starts), PRIMARY KEY(day, code)
            );
            CREATE TABLE IF NOT EXISTS return_questions (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL, mid INTEGER NOT NULL,
                sender INTEGER NOT NULL, posted INTEGER NOT NULL, until INTEGER NOT NULL,
                PRIMARY KEY(chat,topic)
            );
            CREATE TABLE IF NOT EXISTS shift_translation_jobs (
                chat INTEGER,mid INTEGER,code TEXT,version INTEGER,payload TEXT,expires INTEGER,
                retry_at INTEGER DEFAULT 0, PRIMARY KEY(chat,mid));
            CREATE TABLE IF NOT EXISTS shift_questions (
                chat INTEGER, topic INTEGER, code TEXT, mid INTEGER, posted INTEGER, asker INTEGER, target INTEGER,
                mixed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,topic,code));
            CREATE TABLE IF NOT EXISTS shift_clarifications (
                chat INTEGER, mid INTEGER, topic INTEGER, code TEXT, sender INTEGER, day TEXT, posted INTEGER,
                until INTEGER, style TEXT, hour INTEGER, question TEXT, expires INTEGER,
                prompt INTEGER, retry_at INTEGER DEFAULT 0, done INTEGER DEFAULT 0, PRIMARY KEY(chat,mid));
            CREATE INDEX IF NOT EXISTS shift_clarification_due ON shift_clarifications(done,prompt,retry_at);
            CREATE TABLE IF NOT EXISTS shift_clock_habits (
                chat INTEGER,code TEXT,sender INTEGER,style TEXT,hour INTEGER,period INTEGER,learned INTEGER,
                PRIMARY KEY(chat,code,sender,style,hour));
            CREATE TABLE IF NOT EXISTS room_delays (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, sender INTEGER NOT NULL,
                code TEXT NOT NULL, day TEXT NOT NULL, posted INTEGER NOT NULL, starts INTEGER NOT NULL,
                ends INTEGER NOT NULL, pending INTEGER NOT NULL, question TEXT NOT NULL,
                prompt INTEGER, retry_at INTEGER NOT NULL DEFAULT 0, last_mid INTEGER NOT NULL,
                PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS room_delays_active ON room_delays(code,day,ends);
            CREATE TABLE IF NOT EXISTS staff_pauses (
                code TEXT NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL CHECK(ends > starts),
                PRIMARY KEY(code,starts)
            );
            CREATE TABLE IF NOT EXISTS work_resume_updates (
                day TEXT NOT NULL, code TEXT NOT NULL, chat INTEGER NOT NULL, message_id INTEGER NOT NULL,
                posted INTEGER NOT NULL, revision INTEGER NOT NULL, starts INTEGER NOT NULL,
                ends INTEGER NOT NULL CHECK(ends>=starts), PRIMARY KEY(code,day,starts)
            );
            CREATE VIEW IF NOT EXISTS work_pauses AS
                SELECT code,starts,ends FROM staff_pauses UNION ALL
                SELECT code,starts,ends FROM work_resume_updates WHERE ends>starts;
            CREATE VIEW IF NOT EXISTS reported_starts AS
                SELECT day,code,MIN(ends) AS opens FROM work_resume_updates GROUP BY day,code;
            CREATE TABLE IF NOT EXISTS duty_shift_ends (
                day TEXT NOT NULL, code TEXT NOT NULL, ended_at INTEGER NOT NULL,
                PRIMARY KEY(day, code)
            );
            CREATE TABLE IF NOT EXISTS duty_ovn_only (
                day TEXT NOT NULL, code TEXT NOT NULL, posted INTEGER NOT NULL,
                chat INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(day,code)
            );
            CREATE TABLE IF NOT EXISTS duty_overnight (
                day TEXT NOT NULL, code TEXT NOT NULL, flags TEXT NOT NULL,
                eligible INTEGER NOT NULL CHECK(eligible IN (0,1)),
                opens INTEGER NOT NULL, closes INTEGER NOT NULL CHECK(closes > opens),
                PRIMARY KEY(day, code)
            );
            CREATE TABLE IF NOT EXISTS roster_feed (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                chat INTEGER NOT NULL, sender INTEGER NOT NULL,
                sender_is_chat INTEGER NOT NULL CHECK (sender_is_chat IN (0,1))
            );
            CREATE TABLE IF NOT EXISTS duty_update_cursor (
                day TEXT PRIMARY KEY, sent_at INTEGER NOT NULL,
                message_id INTEGER NOT NULL, revision INTEGER NOT NULL, source_chat INTEGER
            );
            CREATE TABLE IF NOT EXISTS duty_posts (
                chat INTEGER NOT NULL, sent_at INTEGER NOT NULL, message_id INTEGER NOT NULL,
                day TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(chat,sent_at,message_id)
            );
            CREATE TABLE IF NOT EXISTS durations (
                code TEXT PRIMARY KEY, minutes INTEGER NOT NULL CHECK(minutes >= 0)
            );
            INSERT INTO durations (code, minutes) VALUES ('', 60)
                ON CONFLICT(code) DO NOTHING;
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY,
                source_chat INTEGER NOT NULL,
                source_message INTEGER NOT NULL,
                code TEXT NOT NULL,
                starts INTEGER NOT NULL,
                ends INTEGER NOT NULL CHECK(ends > starts),
                amount TEXT NOT NULL,
                target_chat INTEGER NOT NULL,
                target_message INTEGER,
                state TEXT NOT NULL CHECK (
                    state IN ('held','sending','sent','uncertain','cancelled','rejected')
                ),
                UNIQUE(source_chat, source_message)
            );
            CREATE INDEX IF NOT EXISTS overlap_booking_by_slot ON bookings(code,starts,ends);
            CREATE INDEX IF NOT EXISTS overlap_booking_end ON bookings(ends);
            CREATE TABLE IF NOT EXISTS overlap_notices (
                id INTEGER PRIMARY KEY, newer INTEGER NOT NULL, older INTEGER NOT NULL, chat INTEGER NOT NULL,
                starts INTEGER NOT NULL, ends INTEGER NOT NULL, old_start INTEGER NOT NULL, old_end INTEGER NOT NULL,
                topic INTEGER NOT NULL, prompt INTEGER, retry_at INTEGER NOT NULL DEFAULT 0, decision TEXT,
                UNIQUE(newer,older,chat,starts,ends,old_start,old_end)
            );
            CREATE TABLE IF NOT EXISTS overlap_answers (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS work_outcalls (
                chat INTEGER NOT NULL, original INTEGER NOT NULL, code TEXT NOT NULL, topic INTEGER NOT NULL,
                posted INTEGER NOT NULL, closing INTEGER NOT NULL, minutes INTEGER NOT NULL,
                base INTEGER NOT NULL, fee INTEGER NOT NULL, departed INTEGER, departure_mid INTEGER, lobby INTEGER,
                booking_id INTEGER REFERENCES bookings(id), cancelled INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat,original)
            );
            CREATE TABLE IF NOT EXISTS work_outcall_events (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, original INTEGER NOT NULL, PRIMARY KEY(chat,mid),
                FOREIGN KEY(chat,original) REFERENCES work_outcalls(chat,original)
            );
            CREATE VIEW IF NOT EXISTS outcall_travel AS
                SELECT o.code, o.departed AS starts, coalesce(b.starts,o.closing) AS ends,
                       CASE WHEN o.booking_id IS NULL THEN 'travelling' ELSE 'travel' END AS kind
                FROM work_outcalls o LEFT JOIN bookings b ON b.id=o.booking_id
                WHERE o.cancelled=0 AND o.departed IS NOT NULL
                AND (b.id IS NULL OR b.state IN ('held','sending','sent','uncertain'));
            CREATE VIEW IF NOT EXISTS work_unavailable AS
                SELECT code,starts,ends FROM work_pauses UNION ALL
                SELECT code,starts,ends FROM outcall_travel WHERE ends>starts;
            CREATE TABLE IF NOT EXISTS ovn_orders (
                order_key TEXT PRIMARY KEY,
                duty_day TEXT NOT NULL,
                agent TEXT NOT NULL,
                origin TEXT NOT NULL,
                service TEXT NOT NULL,
                base_rm INTEGER NOT NULL,
                supplement_rm INTEGER NOT NULL DEFAULT 0,
                total_rm INTEGER NOT NULL CHECK (total_rm = base_rm + supplement_rm)
            );
            CREATE TABLE IF NOT EXISTS ovn_order_members (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id),
                order_key TEXT NOT NULL REFERENCES ovn_orders(order_key)
            );
            CREATE TABLE IF NOT EXISTS ovn_booking_tags (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id),
                duty_day TEXT NOT NULL,
                origin TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ovn_payments (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, order_key TEXT NOT NULL REFERENCES ovn_orders(order_key),
                posted INTEGER NOT NULL, method TEXT NOT NULL, total_rm INTEGER NOT NULL, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS work_ovn_receipts (
                chat INTEGER NOT NULL, message_id INTEGER NOT NULL,
                booking_id INTEGER REFERENCES bookings(id), PRIMARY KEY(chat, message_id)
            );
            CREATE TABLE IF NOT EXISTS pending_ovn_pair_members (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), order_key TEXT NOT NULL,
                duty_day TEXT NOT NULL, agent TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS pending_ovn_pair_key ON pending_ovn_pair_members(order_key);
            CREATE TABLE IF NOT EXISTS work_extensions (
                chat INTEGER NOT NULL, message_id INTEGER NOT NULL, topic INTEGER NOT NULL,
                code TEXT NOT NULL, day TEXT NOT NULL, posted INTEGER NOT NULL,
                minutes INTEGER NOT NULL CHECK(minutes BETWEEN 1 AND 1440), amount TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','started','cancelled')),
                PRIMARY KEY(chat,message_id)
            );
            CREATE INDEX IF NOT EXISTS work_extensions_pending
                ON work_extensions(chat,topic,day) WHERE status='pending';
            CREATE TABLE IF NOT EXISTS room_requests (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, code TEXT NOT NULL,
                posted INTEGER NOT NULL, amount TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_offers (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, code TEXT NOT NULL, topic INTEGER NOT NULL,
                day TEXT NOT NULL, posted INTEGER NOT NULL, origin TEXT NOT NULL,
                amount TEXT NOT NULL, minutes INTEGER NOT NULL, closed INTEGER, close_mid INTEGER,
                booking_id INTEGER REFERENCES bookings(id), close_reason TEXT, PRIMARY KEY(chat,mid),
                UNIQUE(chat,topic,origin), UNIQUE(chat,close_mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_overnights (
                chat INTEGER NOT NULL, original INTEGER NOT NULL, duration_mid INTEGER NOT NULL,
                PRIMARY KEY(chat,original), FOREIGN KEY(chat,original) REFERENCES mirror_offers(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_copies (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, original INTEGER NOT NULL,
                PRIMARY KEY(chat,mid), FOREIGN KEY(chat,original) REFERENCES mirror_offers(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_short_context (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL, original INTEGER NOT NULL,
                last_mid INTEGER NOT NULL, PRIMARY KEY(chat,topic),
                FOREIGN KEY(chat,original) REFERENCES mirror_offers(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_questions (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, original INTEGER NOT NULL,
                posted INTEGER NOT NULL, sender INTEGER NOT NULL, PRIMARY KEY(chat,mid),
                FOREIGN KEY(chat,original) REFERENCES mirror_offers(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS mirror_return_signals (
                chat INTEGER NOT NULL, original INTEGER NOT NULL, mid INTEGER NOT NULL, posted INTEGER NOT NULL,
                sender INTEGER NOT NULL, PRIMARY KEY(chat,original), UNIQUE(chat,mid),
                FOREIGN KEY(chat,original) REFERENCES mirror_offers(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS mirror_wait_day ON mirror_offers(day,code,posted,closed);
            CREATE TABLE IF NOT EXISTS ordinary_visits (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, code TEXT NOT NULL,
                day TEXT NOT NULL, sender INTEGER NOT NULL, job TEXT NOT NULL, posted INTEGER NOT NULL,
                booking_id INTEGER NOT NULL UNIQUE REFERENCES bookings(id), checkout_mid INTEGER,
                PRIMARY KEY(chat,mid), UNIQUE(chat,topic,code,day,sender,job), UNIQUE(chat,checkout_mid)
            );
            CREATE TABLE IF NOT EXISTS arrival_prices (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, desk INTEGER NOT NULL,
                posted INTEGER NOT NULL, booking_id INTEGER NOT NULL REFERENCES bookings(id),
                price_mid INTEGER, price_at INTEGER, amount TEXT,
                PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS recent_arrival_prices ON arrival_prices(chat,topic,posted);
            CREATE TABLE IF NOT EXISTS ordinary_arrivals (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL, mid INTEGER NOT NULL, posted INTEGER NOT NULL,
                worker INTEGER NOT NULL, booking_id INTEGER NOT NULL REFERENCES bookings(id),
                PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS booking_attendance (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), chat INTEGER NOT NULL,
                mid INTEGER NOT NULL, posted INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS no_show_releases (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), deadline INTEGER NOT NULL,
                released_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS early_bookings (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), day TEXT NOT NULL, code TEXT NOT NULL,
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, posted INTEGER NOT NULL,
                scheduled INTEGER NOT NULL, expires INTEGER NOT NULL, question TEXT NOT NULL,
                prompt INTEGER, retry_at INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending',
                UNIQUE(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS booking_waits (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), chat INTEGER NOT NULL,
                topic INTEGER NOT NULL, mid INTEGER NOT NULL, posted INTEGER NOT NULL,
                follow_up INTEGER NOT NULL, UNIQUE(chat,mid)
            );
            CREATE TRIGGER IF NOT EXISTS finish_booking_wait AFTER UPDATE OF state,starts ON bookings
            WHEN new.state!='sent' OR new.starts!=old.starts BEGIN
                DELETE FROM booking_waits WHERE booking_id=new.id;
            END;
            CREATE TRIGGER IF NOT EXISTS finish_wait_at_checkin AFTER INSERT ON ordinary_visits BEGIN
                DELETE FROM booking_waits WHERE booking_id=new.booking_id;
            END;
            CREATE TABLE IF NOT EXISTS early_shift_openings (
                booking_id INTEGER PRIMARY KEY, day TEXT NOT NULL, code TEXT NOT NULL, opens INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS early_open_by_day ON early_shift_openings(day,code);
            CREATE TABLE IF NOT EXISTS no_show_policy (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), enabled_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cc_trials (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, posted INTEGER NOT NULL, code TEXT NOT NULL,
                candidates TEXT NOT NULL, proposed INTEGER, quoted INTEGER, had_reply INTEGER NOT NULL,
                decision TEXT NOT NULL, resolved TEXT, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS room_rebook_events (
                booking_id INTEGER NOT NULL REFERENCES bookings(id), mid INTEGER NOT NULL, action TEXT NOT NULL,
                posted INTEGER, PRIMARY KEY(booking_id,mid)
            );
            CREATE TABLE IF NOT EXISTS work_cancel_events (
                chat INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(chat, message_id)
            );
            CREATE TABLE IF NOT EXISTS ovn_reference_groups (chat INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS ovn_reference_messages (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, version INTEGER NOT NULL,
                cancelled INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS ovn_roster_events (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, code TEXT NOT NULL, day TEXT NOT NULL,
                status TEXT NOT NULL, PRIMARY KEY(chat,mid,code,day)
            );
            CREATE TABLE IF NOT EXISTS ovn_reference_slots (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, code TEXT NOT NULL, day TEXT NOT NULL,
                starts INTEGER, minutes INTEGER, PRIMARY KEY(chat,mid,code)
            );
            CREATE INDEX IF NOT EXISTS ovn_reference_by_day ON ovn_reference_slots(day,code);
            CREATE TABLE IF NOT EXISTS ovn_reference_updates (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, code TEXT NOT NULL,
                original INTEGER NOT NULL, day TEXT NOT NULL, version INTEGER NOT NULL,
                PRIMARY KEY(chat,mid,code)
            );
            CREATE INDEX IF NOT EXISTS ovn_updates_by_original
                ON ovn_reference_updates(chat,original,code,day,version);
            CREATE TABLE IF NOT EXISTS ovn_decisions (
                chat INTEGER, mid INTEGER, topic INTEGER, revision INTEGER, old_slots TEXT,
                proposed TEXT, state TEXT, body TEXT, source TEXT, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS ovn_review_prior_versions (
                chat INTEGER, mid INTEGER, old_mid INTEGER, code TEXT, day TEXT,
                starts INTEGER, minutes INTEGER, PRIMARY KEY(chat,mid,old_mid,code)
            );
            CREATE TABLE IF NOT EXISTS ovn_reference_revisions (
                chat INTEGER, mid INTEGER, code TEXT, day TEXT, successor INTEGER,
                PRIMARY KEY(chat,mid,code,day)
            );
            CREATE VIEW IF NOT EXISTS active_ovn_references AS
                SELECT s.* FROM ovn_reference_slots s JOIN ovn_reference_groups USING(chat)
                WHERE NOT EXISTS (SELECT 1 FROM ovn_reference_revisions v
                    WHERE (v.chat,v.mid,v.code,v.day)=(s.chat,s.mid,s.code,s.day));
            CREATE TABLE IF NOT EXISTS ovn_reference_topics (
                chat INTEGER, mid INTEGER, topic INTEGER NOT NULL, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS ovn_hold_policy (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), first_day TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ovn_hold_resolutions (
                chat INTEGER, mid INTEGER, code TEXT, day TEXT, booking_id INTEGER,
                resolved_at INTEGER NOT NULL, PRIMARY KEY(chat,mid,code,day)
            );
            CREATE VIEW IF NOT EXISTS pending_ovn_references AS
                SELECT s.* FROM active_ovn_references s WHERE NOT EXISTS (
                    SELECT 1 FROM ovn_hold_resolutions h WHERE (h.chat,h.mid,h.code,h.day)=(s.chat,s.mid,s.code,s.day));
            CREATE TABLE IF NOT EXISTS ovn_off_alerts (
                chat INTEGER, mid INTEGER, day TEXT, workers TEXT, retry_at INTEGER,
                PRIMARY KEY(chat,mid,day,workers)
            );
            CREATE TABLE IF NOT EXISTS ovn_reference_details (
                chat INTEGER, mid INTEGER, body TEXT, source TEXT, PRIMARY KEY(chat,mid)
            );
            CREATE TABLE IF NOT EXISTS ovn_source_topics (
                chat INTEGER NOT NULL, topic INTEGER NOT NULL CHECK(topic>0), PRIMARY KEY(chat,topic)
            );
            CREATE TABLE IF NOT EXISTS joint_outcall_notes (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER NOT NULL, version INTEGER NOT NULL,
                sig TEXT NOT NULL, local TEXT NOT NULL, title TEXT NOT NULL, hours INTEGER NOT NULL,
                venue TEXT NOT NULL, sessions INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0, sp_chat INTEGER, sp_mid INTEGER,
                PRIMARY KEY(chat,mid)
            );
            CREATE INDEX IF NOT EXISTS joint_outcall_signature ON joint_outcall_notes(sig,revoked);
            CREATE TABLE IF NOT EXISTS sp_ovn_evidence (
                chat INTEGER NOT NULL, mid INTEGER NOT NULL, topic INTEGER,
                version INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
                title TEXT NOT NULL, day TEXT, codes TEXT, starts INTEGER, minutes INTEGER,
                total TEXT, mode TEXT, venue TEXT, sessions TEXT, price_split TEXT, PRIMARY KEY (chat,mid)
            );
            CREATE INDEX IF NOT EXISTS sp_ovn_signature ON sp_ovn_evidence(day,codes,starts,minutes);
            CREATE TABLE IF NOT EXISTS work_ovn_originals (
                order_key TEXT PRIMARY KEY, day TEXT NOT NULL, codes TEXT NOT NULL, starts INTEGER NOT NULL,
                minutes INTEGER NOT NULL, total TEXT, mode TEXT, venue TEXT, sessions TEXT, price_split TEXT
            );
            CREATE INDEX IF NOT EXISTS work_ovn_signature ON work_ovn_originals(day,codes,starts,minutes);
            CREATE TABLE IF NOT EXISTS booking_revisions (
                booking_id INTEGER PRIMARY KEY REFERENCES bookings(id), version INTEGER NOT NULL,
                seq INTEGER NOT NULL, mid INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS work_retime_events (
                chat INTEGER NOT NULL, message_id INTEGER NOT NULL, posted INTEGER NOT NULL,
                booking_id INTEGER NOT NULL REFERENCES bookings(id), applied INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(chat,message_id)
            );
            CREATE INDEX IF NOT EXISTS retime_by_booking ON work_retime_events(booking_id,posted);
            CREATE INDEX IF NOT EXISTS work_delivery_message ON bookings(target_chat,target_message) WHERE target_message IS NOT NULL;
            CREATE INDEX IF NOT EXISTS ovn_tags_by_day ON ovn_booking_tags(duty_day);
            CREATE INDEX IF NOT EXISTS appointments_by_code
                ON bookings(code, starts, ends);
        """)
        # Existing databases predate tracking edits that change a roster's date.
        with self._write() as db:
            if not any(row["name"] == "proposed_markup" for row in db.execute("PRAGMA table_info(availability_board_history)")):
                db.execute("ALTER TABLE availability_board_history ADD COLUMN proposed_markup TEXT")
            if db.execute("SELECT 1 FROM live_availability WHERE kind='list' LIMIT 1").fetchone():
                # Preserve the subscribed reply and outstanding edit receipts across upgrades.
                day = duty_day(datetime.now(MYT))
                cutoff = _timestamp(datetime.combine(day, time(3), _LEDGER_MYT))
                db.execute("""INSERT OR IGNORE INTO live_availability(chat,topic,kind,command_mid,duration,pages,private)
                    SELECT chat,topic,'list:' || duration,command_mid,duration,after_pages,private FROM (
                        SELECT h.*,b.private,row_number() OVER (
                            PARTITION BY h.chat,h.topic,h.duration ORDER BY h.command_mid DESC,h.id DESC) AS latest
                        FROM live_availability b JOIN availability_board_history h
                            ON h.chat=b.chat AND h.topic=b.topic AND h.kind=b.kind
                        WHERE b.kind='list' AND h.duration!=b.duration AND h.stamp>=?
                            AND h.status='confirmed' AND h.after_pages IS NOT NULL) WHERE latest=1""", (cutoff,))
                db.execute("UPDATE availability_board_history SET kind='list:' || duration WHERE kind='list'")
                db.execute("""UPDATE board_sync_failures SET kind='list:' || (
                    SELECT duration FROM live_availability b WHERE b.chat=board_sync_failures.chat
                    AND b.topic=board_sync_failures.topic AND b.kind='list')
                    WHERE kind='list' AND EXISTS (SELECT 1 FROM live_availability b
                    WHERE b.chat=board_sync_failures.chat AND b.topic=board_sync_failures.topic AND b.kind='list')""")
                db.execute("UPDATE live_availability SET kind='list:' || duration WHERE kind='list'")
            # Keep the preceding private /now reply editable across commands and upgrades.
            db.execute("""INSERT OR IGNORE INTO live_availability(chat,topic,kind,command_mid,duration,pages,private)
                SELECT h.chat,h.topic,'now_previous',h.command_mid,h.duration,h.after_pages,1
                FROM live_availability b JOIN availability_board_history h ON h.id=(
                    SELECT max(p.id) FROM availability_board_history p WHERE p.chat=b.chat AND p.topic=b.topic
                    AND p.kind='now' AND p.command_mid<b.command_mid AND p.status='confirmed' AND p.after_pages IS NOT NULL)
                WHERE b.kind='now' AND b.private=1""")
            pause_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='work_pauses'").fetchone()[0]
            previous_wait = db.execute("SELECT sql FROM sqlite_master WHERE name='early_wait_intervals'").fetchone()
            if previous_wait and "booking_waits" not in previous_wait[0]:
                db.execute("""INSERT OR IGNORE INTO booking_waits(booking_id,chat,topic,mid,posted,follow_up)
                    SELECT q.booking_id,q.chat,q.topic,coalesce(q.prompt,q.mid),q.scheduled,q.expires
                    FROM early_bookings q JOIN bookings b ON b.id=q.booking_id
                    WHERE q.status='waiting' AND b.state='sent' AND q.scheduled=b.starts
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)""")
                db.execute("DROP VIEW early_wait_intervals")
            wait_columns = {r["name"] for r in db.execute("PRAGMA table_info(booking_waits)")}
            if "arrived" not in wait_columns:
                db.execute("ALTER TABLE booking_waits ADD COLUMN arrived INTEGER NOT NULL DEFAULT 0")
            if "prompt_mid" not in wait_columns:
                db.execute("ALTER TABLE booking_waits ADD COLUMN prompt_mid INTEGER")
                db.execute("ALTER TABLE booking_waits ADD COLUMN answer_by INTEGER")
                db.execute("ALTER TABLE booking_waits ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0")
            # The wait blocks availability until check-in, cancellation or a delivered prompt timing out.
            db.execute("""CREATE VIEW IF NOT EXISTS early_wait_intervals AS
                SELECT w.booking_id,b.code,b.ends AS starts,
                       CAST(strftime('%s','9999-12-30') AS INTEGER) AS ends
                FROM booking_waits w JOIN bookings b ON b.id=w.booking_id WHERE b.state='sent'""")
            db.execute("""CREATE VIEW IF NOT EXISTS accepted_early_starts AS
                SELECT q.code,q.day,q.posted,q.scheduled FROM early_bookings q
                JOIN bookings b ON b.id=q.booking_id JOIN routes r ON r.code=q.code AND r.target=q.chat
                WHERE q.status='accepted' AND b.state='sent' AND q.scheduled=b.starts""")
            db.execute("""CREATE VIEW IF NOT EXISTS effective_room_pauses AS
                SELECT u.*, CASE WHEN u.day_off=1 THEN u.ends ELSE min(u.ends,coalesce(
                    (SELECT min(a.scheduled) FROM accepted_early_starts a WHERE a.code=u.code
                     AND a.day=u.day AND a.posted>=u.revision),u.ends)) END AS effective_end
                FROM work_resume_updates u""")
            db.execute("""CREATE VIEW IF NOT EXISTS booking_time_blocks AS
                SELECT code,starts,ends,NULL AS opening_revision,NULL AS waiting_for FROM staff_pauses UNION ALL
                SELECT code,starts,effective_end,CASE WHEN day_off=0 THEN revision END,NULL
                    FROM effective_room_pauses WHERE effective_end>starts UNION ALL
                SELECT code,starts,ends,NULL,NULL FROM room_delays WHERE ends>starts UNION ALL
                SELECT code,posted,expires,NULL,NULL FROM dispatch_questions WHERE done=0 UNION ALL
                SELECT code,starts,ends,NULL,booking_id FROM early_wait_intervals UNION ALL
                SELECT code,starts,ends,NULL,NULL FROM outcall_travel WHERE ends>starts""")
            if "early_wait_intervals" not in pause_sql:
                db.execute("DROP VIEW work_pauses")
                db.execute("""CREATE VIEW work_pauses AS SELECT code,starts,ends FROM staff_pauses UNION ALL
                    SELECT code,starts,effective_end FROM effective_room_pauses WHERE effective_end>starts UNION ALL
                    SELECT code,starts,ends FROM room_delays WHERE ends>starts UNION ALL
                    SELECT code,posted,expires FROM dispatch_questions WHERE done=0 UNION ALL
                    SELECT code,starts,ends FROM early_wait_intervals WHERE ends>starts""")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_now'").fetchone():
                db.execute("""INSERT OR IGNORE INTO live_availability(chat,topic,command_mid,kind,duration,pages)
                              SELECT chat,topic,command_mid,'now',duration,pages FROM live_now""")
                db.execute("DROP TABLE live_now")
            if not any(row["name"] == "sessions" for row in db.execute("PRAGMA table_info(joint_outcall_notes)")):
                db.execute("ALTER TABLE joint_outcall_notes ADD COLUMN sessions INTEGER NOT NULL DEFAULT 0")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(mirror_offers)")}
            if "close_reason" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN close_reason TEXT")
            if "closed_by" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN closed_by INTEGER")
            if "forwarded" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN forwarded INTEGER NOT NULL DEFAULT 0")
                # The origin key already contains the original Telegram timestamp. Only a
                # user forward can arrive later than that timestamp in the stored format.
                for row in db.execute("SELECT chat,mid,origin,posted FROM mirror_offers").fetchall():
                    parts = row["origin"].split(":", 2)
                    if len(parts) == 3 and parts[1].isdigit() and int(parts[1]) < row["posted"]:
                        db.execute("UPDATE mirror_offers SET forwarded=1 WHERE chat=? AND mid=?",
                                   (row["chat"], row["mid"]))
            self._restore_mirror_prices(db)
            db.execute("CREATE INDEX IF NOT EXISTS mirror_by_origin ON mirror_offers(origin,forwarded)")
            # A check-in settles the shared offer even after checkout. Keep its original
            # second for historical queries. Identical native posts alone cannot link rooms.
            if "arrival_ref" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN arrival_ref INTEGER")
            if "acknowledged" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN acknowledged INTEGER")
            if "arrival_activity" not in columns:
                db.execute("ALTER TABLE mirror_offers ADD COLUMN arrival_activity INTEGER")
                db.execute("DROP VIEW IF EXISTS mirror_wait_intervals")
                db.execute("DROP VIEW IF EXISTS mirror_candidate_status")
            db.execute(f"""CREATE VIEW IF NOT EXISTS mirror_candidate_status AS
                SELECT o.*, CASE WHEN o.arrival_activity IS NOT NULL OR o.acknowledged IS NULL
                    THEN min(coalesce(o.arrival_activity,o.posted)+{CHECKIN_GRACE_SECONDS},
                    CAST(strftime('%s',o.day||'T03:00:00+08:00','+1 day') AS INTEGER))
                    ELSE CAST(strftime('%s',o.day||'T03:00:00+08:00','+1 day') AS INTEGER) END AS deadline, (
                    SELECT MIN(v.posted) FROM mirror_offers winner
                    JOIN ordinary_visits v ON v.booking_id=winner.booking_id
                    WHERE winner.origin=o.origin AND (winner.chat<>o.chat OR winner.mid<>o.mid)
                      AND (o.forwarded=1 OR winner.forwarded=1)
                      AND NOT EXISTS (SELECT 1 FROM mirror_offers native
                          WHERE native.origin=o.origin AND native.forwarded=0 LIMIT 1 OFFSET 1)
                ) AS peer_checkin FROM mirror_offers o""")
            db.execute("""CREATE VIEW IF NOT EXISTS mirror_wait_intervals AS
                SELECT o.code,o.day,o.posted AS starts,
                    min(coalesce(o.closed,o.deadline),coalesce(o.peer_checkin,o.deadline),o.deadline) AS ends
                FROM mirror_candidate_status o
                JOIN routes r ON r.code=o.code AND r.target=o.chat""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(room_requests)")}
            if "minutes" not in columns:
                db.execute("ALTER TABLE room_requests ADD COLUMN minutes INTEGER")
            if "worker_user" not in columns:
                db.execute("ALTER TABLE room_requests ADD COLUMN worker_user INTEGER")
            if "service" not in {row["name"] for row in db.execute("PRAGMA table_info(work_outcalls)")}:
                db.execute("ALTER TABLE work_outcalls ADD COLUMN service TEXT")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(work_order_reviews)")}
            if "reason" not in columns:
                db.execute("ALTER TABLE work_order_reviews ADD COLUMN reason TEXT NOT NULL DEFAULT 'wrong_room'")
            if "hold_ends" not in columns:
                db.execute("ALTER TABLE work_order_reviews ADD COLUMN hold_ends INTEGER")
                # Legacy cases kept the signal category and timestamp, but not its text.
                # Carry forward only open check-ins still inside their first hour.
                db.execute("""UPDATE work_order_reviews SET hold_ends=(posted/60)*60+3600
                    WHERE reason='checkin' AND closed=0 AND posted<=CAST(strftime('%s','now') AS INTEGER)
                    AND (posted/60)*60+3600>CAST(strftime('%s','now') AS INTEGER)""")
            if "automatic_outcome" not in columns:
                db.execute("ALTER TABLE work_order_reviews ADD COLUMN automatic_outcome TEXT")
            # A recognized check-in is itself evidence of occupancy, even when no
            # appointment can be linked. Closing its case must not release the hold.
            db.execute("""UPDATE work_order_reviews SET closed=1, automatic_outcome='checkin_hold'
                          WHERE closed=0 AND reason='checkin' AND hold_ends IS NOT NULL""")
            # Review completion is administrative. Occupancy follows the original
            # Telegram minute until expiry or a booking linked to this same event.
            db.execute("""CREATE INDEX IF NOT EXISTS work_review_checkins
                          ON work_order_reviews(group_code,hold_ends) WHERE hold_ends IS NOT NULL""")
            db.execute("""CREATE VIEW IF NOT EXISTS checkin_holds AS
                SELECT r.group_code AS code, (r.posted/60)*60 AS starts, r.hold_ends AS ends
                FROM work_order_reviews r WHERE r.hold_ends IS NOT NULL
                  AND NOT EXISTS (SELECT 1 FROM work_ovn_receipts p JOIN bookings b ON b.id=p.booking_id
                      WHERE p.chat=r.chat AND p.message_id=r.message_id AND b.code=r.group_code AND b.target_chat=r.chat)
                  AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.source_chat=r.chat AND b.source_message=r.message_id
                      AND b.code=r.group_code AND b.target_chat=r.chat)""")
            block_view = db.execute("SELECT sql FROM sqlite_master WHERE name='availability_blocks'").fetchone()
            if block_view and "room_dispatches" not in block_view[0]:
                db.execute("DROP VIEW availability_blocks")
            db.execute("""CREATE VIEW IF NOT EXISTS availability_blocks AS
                SELECT code,starts,ends FROM work_unavailable UNION ALL
                SELECT code,starts,ends FROM checkin_holds UNION ALL
                SELECT d.code,d.posted,d.expires FROM room_dispatches d JOIN routes r
                ON r.code=d.code AND r.target=d.chat WHERE d.closed=0 AND d.booking_id IS NULL""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(duty_update_cursor)")}
            if "source_chat" not in columns:
                db.execute("ALTER TABLE duty_update_cursor ADD COLUMN source_chat INTEGER")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(work_resume_updates)")}
            if "retrospective_start" not in columns:
                db.execute("ALTER TABLE work_resume_updates ADD COLUMN retrospective_start INTEGER")
                db.execute("DROP VIEW reported_starts")
                db.execute("""CREATE VIEW reported_starts AS
                    SELECT day,code,MIN(COALESCE(retrospective_start,ends)) AS opens
                    FROM work_resume_updates GROUP BY day,code""")

            if "day_off" not in columns:
                db.execute("ALTER TABLE work_resume_updates ADD COLUMN day_off INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE VIEW IF NOT EXISTS effective_shift_ends AS
                SELECT day,code,MIN(ended_at) AS ended_at FROM (
                    SELECT day,code,ended_at FROM duty_shift_ends UNION ALL
                    SELECT u.day,u.code,u.starts FROM work_resume_updates u
                    WHERE u.day_off=1 AND NOT EXISTS (SELECT 1 FROM work_resume_updates later
                        WHERE later.code=u.code AND later.day=u.day AND later.starts>u.starts)
                ) GROUP BY day,code""")
            reported_sql = db.execute("SELECT sql FROM sqlite_master WHERE name='reported_starts'").fetchone()[0]
            if "room_delays" not in reported_sql:
                db.execute("DROP VIEW reported_starts")
                db.execute("""CREATE VIEW reported_starts AS SELECT day,code,MIN(t) AS opens FROM (
                    SELECT day,code,COALESCE(retrospective_start,ends) AS t FROM work_resume_updates
                    UNION ALL SELECT day,code,ends FROM room_delays WHERE pending=0 AND last_mid>0)
                    GROUP BY day,code""")

            shift_view = db.execute("SELECT sql FROM sqlite_master WHERE name='room_shift_starts'").fetchone()
            if shift_view and "early_shift_openings" not in shift_view[0]:
                db.execute("DROP VIEW room_shift_starts")
            db.execute("""CREATE VIEW IF NOT EXISTS room_shift_starts AS
                WITH checkins(day,code,posted) AS (
                    SELECT day,code,posted FROM ordinary_visits
                    UNION ALL
                    SELECT r.day,r.group_code,r.posted FROM work_order_reviews r
                    JOIN review_visit_signals v ON v.case_id=r.id
                    WHERE r.reason='checkin' AND r.hold_ends IS NOT NULL
                    UNION ALL
                    SELECT e.day,e.code,b.starts FROM work_extensions e
                    JOIN bookings b ON b.source_chat=e.chat AND b.source_message=e.message_id
                    WHERE e.status='started'
                    UNION ALL
                    SELECT date(o.posted,'unixepoch','+5 hours'),o.code,b.starts
                    FROM work_outcalls o JOIN bookings b ON b.id=o.booking_id
                    UNION ALL
                    SELECT date(b.starts,'unixepoch','+5 hours'),b.code,a.posted
                    FROM booking_attendance a JOIN bookings b ON b.id=a.booking_id
                ), openings(day,code,opens) AS (
                    SELECT day,code,opens FROM reported_starts
                    UNION ALL SELECT day,code,opens FROM early_shift_openings
                    UNION ALL SELECT day,code,scheduled FROM accepted_early_starts
                    UNION ALL
                    SELECT day,code,max((posted/60)*60,CAST(strftime('%s',day||'T11:00:00+08:00') AS INTEGER))
                    FROM checkins
                )
                SELECT day,code,min(opens) AS opens FROM openings GROUP BY day,code""")

            db.execute(f"""CREATE VIEW IF NOT EXISTS room_booking_overlaps AS
                SELECT n.id AS newer, o.id AS older, n.target_chat AS chat, n.code, n.starts, n.ends,
                       o.starts AS old_start, o.ends AS old_end,
                       min(n.ends,o.ends)-max(n.starts,o.starts) AS seconds,
                       CASE WHEN n.source_chat=n.target_chat THEN n.source_message ELSE n.target_message END AS original,
                       coalesce(i.topic,0) AS topic
                FROM bookings n JOIN routes r ON r.code=n.code AND r.target=n.target_chat
                JOIN bookings o ON o.code=n.code AND o.id<n.id AND o.state IN {OCCUPIED}
                    AND o.starts<n.ends AND o.ends>n.starts
                LEFT JOIN booking_intake i ON i.chat=n.target_chat AND i.mid=CASE
                    WHEN n.source_chat=n.target_chat THEN n.source_message ELSE n.target_message END
                WHERE n.state IN {OCCUPIED} AND min(n.ends,o.ends)-max(n.starts,o.starts)>1800""")

    def overlap_answer(self, message, choice):
        chat, mid = message["chat"]["id"], message["message_id"]
        posted, topic = message["date"], source_topic(message) or 0
        reply = message.get("reply_to_message")
        if reply and (reply.get("chat", {}).get("id") != chat or source_topic(reply) != source_topic(message)):
            return None
        ref = reply.get("message_id") if reply else None
        with self._write() as db:
            if db.execute("SELECT 1 FROM overlap_answers WHERE chat=? AND mid=?", (chat,mid)).fetchone():
                return ""
            rows = db.execute("""SELECT a.id,a.newer,v.code,v.starts,v.ends FROM overlap_notices a
                JOIN room_booking_overlaps v USING(newer,older,chat,starts,ends,old_start,old_end)
                WHERE a.chat=? AND a.topic=? AND a.decision IS NULL AND a.prompt<? AND min(v.ends,v.old_end)>?
                  AND (? IS NULL OR ? IN (a.prompt,v.original)) ORDER BY a.newer""",
                (chat,topic,mid,posted,ref,ref)).fetchall()
            if not rows:
                if ref and db.execute("SELECT 1 FROM overlap_notices WHERE chat=? AND topic=? AND prompt=?",
                                      (chat,topic,ref)).fetchone():
                    return "This overlap has already been handled or the booking times have changed."
                return None
            db.execute("INSERT INTO overlap_answers VALUES(?,?)",(chat,mid))
            if len({r["newer"] for r in rows})>1:
                return "Several new bookings overlap. Reply new or cc directly to the relevant alert."
            row=rows[0]
            if choice=="cc":
                db.execute(f"UPDATE bookings SET state='cancelled' WHERE id=? AND state IN {OCCUPIED}", (row["newer"],))
                db.execute("INSERT OR IGNORE INTO room_rebook_events VALUES(?,?,'cancel',NULL)", (row["newer"],mid))
            db.execute("""UPDATE overlap_notices SET decision=? WHERE newer=? AND chat=?
                          AND starts=? AND ends=? AND decision IS NULL""",
                       (choice,row["newer"],chat,row["starts"],row["ends"]))
            start=datetime.fromtimestamp(row["starts"],MYT)
            slot=_slot_range(start,datetime.fromtimestamp(row["ends"],MYT),duty_day(start))
            action="confirmed" if choice=="new" else "cancelled"
            return f"{row['code']} {slot} new booking {action}."

    def close(self):
        with self._lock:
            self._closing = True
            stop_worker = self._stop_board_worker
        if stop_worker:
            stop_worker()
        with self._lock:
            self._db.close()

    @contextmanager
    def read_snapshot(self):
        """Allow related schedule reads to share the same SQLite snapshot."""
        with self._lock:
            if self._db.in_transaction:
                yield
            else:
                with self._db:
                    self._db.execute("BEGIN")
                    yield

    @contextmanager
    def _write(self):
        # Serialize the availability check and reservation even across processes.
        with self._lock:
            if self._db.in_transaction:
                # A context update and the existing booking writer share one atomic transaction.
                self._db.execute("SAVEPOINT nested_ledger_write")
                try:
                    yield self._db
                except BaseException:
                    self._db.execute("ROLLBACK TO nested_ledger_write")
                    raise
                finally:
                    self._db.execute("RELEASE nested_ledger_write")
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                before = self._db.total_changes
                yield self._db
                self._db.commit()
                if self._db.total_changes != before:
                    self.availability_changed.set()
            except BaseException:
                self._db.rollback()
                raise

    def set_source(self, chat_id, enabled=True, *, topic=None):
        with self._write() as db:
            if topic is not None:
                if enabled:
                    db.execute("INSERT OR IGNORE INTO source_topics VALUES (?,?)", (chat_id, topic))
                    # A topic binding explicitly narrows any legacy whole-forum binding.
                    db.execute("DELETE FROM sources WHERE chat=?", (chat_id,))
                    return True
                return db.execute("DELETE FROM source_topics WHERE chat=? AND topic=?",
                                  (chat_id, topic)).rowcount > 0
            if enabled:
                db.execute("INSERT OR IGNORE INTO sources VALUES (?)", (chat_id,))
                return True
            else:
                return db.execute("DELETE FROM sources WHERE chat=?", (chat_id,)).rowcount > 0

    def add_source(self, chat_id, *, topic=None):
        self.set_source(chat_id, topic=topic)

    def is_source(self, chat_id, topic=None):
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM sources WHERE chat=? UNION ALL "
                "SELECT 1 FROM source_topics WHERE chat=? AND topic=? LIMIT 1",
                (chat_id, chat_id, topic)
            ).fetchone() is not None

    def has_source(self, chat_id):
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM sources WHERE chat=? UNION ALL "
                "SELECT 1 FROM source_topics WHERE chat=? LIMIT 1", (chat_id, chat_id)
            ).fetchone() is not None

    def is_ovn_source(self, chat, topic=None):
        """A passive OVN topic provides evidence without authorizing order dispatch."""
        with self._lock:
            return self.is_source(chat, topic) or self._db.execute(
                "SELECT 1 FROM ovn_source_topics WHERE chat=? AND topic=?", (chat,topic)
            ).fetchone() is not None

    def set_ovn_topic_for_group(self, message, *, enabled=True):
        """Bind only the sender's current topic. The caller checks the owner's or local admin's role."""
        if message.get("edit_date") or not _direct_worker_author(message):
            return "unauthorized"
        chat = message.get("chat") or {}
        topic = message.get("message_thread_id")
        with self._write() as db:
            if (chat.get("type") != "supergroup" or not chat.get("is_forum")
                    or type(chat.get("id")) is not int or chat["id"] >= 0
                    or not message.get("is_topic_message") or type(topic) is not int or topic <= 1):
                return "wrong_topic"
            chat_id = chat["id"]
            if self.is_destination(chat_id) or self.is_roster_feed(chat_id):
                return "reserved"
            if enabled:
                added = db.execute("INSERT OR IGNORE INTO ovn_source_topics(chat,topic) VALUES(?,?)",
                                   (chat_id, topic)).rowcount
                return "added" if added else "present"
            removed = db.execute("DELETE FROM ovn_source_topics WHERE chat=? AND topic=?",
                                 (chat_id, topic)).rowcount
            return "removed" if removed else "absent"

    def revoke_sp_overnight(self, chat, topic, original_mid, *, verified_original=False):
        """A direct cancellation withdraws source evidence only, even across redelivery."""
        if type(original_mid) is not int or original_mid <= 0:
            return
        with self._write() as db:
            if not self.is_ovn_source(chat, topic) or self.is_destination(chat):
                return
            if verified_original:
                # The reply can arrive first. Remember it only if the quoted original
                # is itself a recognized order; ordinary cancelled chat is not indexed.
                db.execute("""INSERT INTO sp_ovn_evidence(chat,mid,topic,version,revoked,title)
                              VALUES(?,?,?,0,1,'') ON CONFLICT(chat,mid) DO NOTHING""",
                           (chat,original_mid,topic))
            db.execute("UPDATE sp_ovn_evidence SET revoked=1,day=NULL "
                       "WHERE chat=? AND mid=? AND topic IS ?", (chat,original_mid,topic))

    def observe_sp_overnight(self, chat, mid, topic, revision, title, order, *, edited=False):
        """Index a scoped SP original, never reserve, forward or write a booking here."""
        if type(mid) is not int or mid <= 0 or type(revision) is not int or revision <= 0:
            return
        fields = _overnight_match_fields(order) if order is not None else None
        title = " ".join((title or "").split())
        if not title or not fields:
            if not edited:
                return
            fields = (None,) * 9  # A retracted or unrecognizable edit supersedes the old original.
        version = revision * 2 + int(edited)
        with self._write() as db:
            if not self.is_ovn_source(chat, topic) or self.is_destination(chat):
                return
            prior = db.execute("SELECT version,revoked,topic,day,codes,starts,minutes,total,mode,venue,sessions,price_split "
                               "FROM sp_ovn_evidence WHERE chat=? AND mid=?", (chat,mid)).fetchone()
            if prior and (prior["revoked"] or prior["topic"] != topic):
                return
            if prior and prior["version"] >= version:
                if prior["version"] == version and edited and tuple(prior)[3:] != fields:
                    # Telegram edit timestamps have second precision. Unordered contradictory
                    # edits from the same second cannot establish an origin.
                    db.execute("UPDATE sp_ovn_evidence SET day=NULL WHERE chat=? AND mid=?", (chat,mid))
                return
            db.execute("INSERT OR REPLACE INTO sp_ovn_evidence VALUES(?,?,?,?,0,?,?,?,?,?,?,?,?,?,?)",
                       (chat, mid, topic, version, title, *fields))

    def joint_outcall_note(self, message, order, *, source, cancelled=False, detail=False):
        """Associate by the full dated signature. Only work-room evidence can reserve time."""
        chat, mid = message["chat"]["id"], message["message_id"]
        topic = source_topic(message) or 0
        version = message.get("edit_date") or message["date"]
        shares = dict(order.shares) if order else {}
        with self._write() as db:
            bound = self.work_codes(chat)
            if source:
                if bound or not self.is_ovn_source(chat,source_topic(message)):
                    return
                local = ""
            else:
                if len(bound)!=1 or (shares and bound[0] not in shares) or self.is_roster_feed(chat):
                    return
                local = bound[0]
            old = db.execute("SELECT * FROM joint_outcall_notes WHERE chat=? AND mid=?", (chat,mid)).fetchone()
            if old and (old["revoked"] or old["version"]>version or old["topic"]!=topic):
                return
            if old and source and (cancelled or not order or old["sig"]!=order.signature):
                db.execute("UPDATE joint_outcall_notes SET sp_chat=NULL,sp_mid=NULL WHERE sp_chat=? AND sp_mid=?",
                           (chat,mid))
            if cancelled or not order:
                if not old and not order:
                    return
                db.execute("""INSERT INTO joint_outcall_notes(chat,mid,topic,version,sig,local,title,hours,venue,revoked)
                              VALUES(?,?,?,?,?,?,?,?,?,1) ON CONFLICT(chat,mid) DO UPDATE SET revoked=1""",
                           (chat,mid,topic,version,order.signature if order else old["sig"],local,"",0,""))
                return
            if detail and old and old["sig"]!=order.signature:
                return
            hours = order.hours
            if old and old["sig"]==order.signature and not hours and not message.get("edit_date"):
                hours = old["hours"]
            title = _sp_source_title(message["chat"].get("title") or "") if source else ""
            if source and not title:
                return
            db.execute("""INSERT INTO joint_outcall_notes(chat,mid,topic,version,sig,local,title,hours,venue,sessions)
                          VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET
                          version=excluded.version,sig=excluded.sig,title=excluded.title,hours=excluded.hours,
                          venue=excluded.venue,sessions=excluded.sessions""",
                       (chat,mid,topic,version,order.signature,local,title,hours,order.venue,order.sessions))
            notes = db.execute("SELECT * FROM joint_outcall_notes WHERE sig=? AND revoked=0 ORDER BY mid",
                               (order.signature,)).fetchall()
            sources = [n for n in notes if not n["local"] and self.is_ovn_source(n["chat"],n["topic"] or None)]
            work = [n for n in notes if n["local"] and self.get_route(n["local"])==n["chat"]]
            db.execute("UPDATE joint_outcall_notes SET sp_chat=NULL,sp_mid=NULL WHERE sig=? AND local<>''",
                       (order.signature,))
            if len(sources)!=1 or not work:
                return
            sp = sources[0]
            venues = {" ".join(n["venue"].casefold().split()) for n in [sp,*work] if n["venue"]}
            sessions = {n["sessions"] for n in [sp,*work] if n["sessions"]}
            if len(venues)>1 or len(sessions)>1:
                return
            db.execute("UPDATE joint_outcall_notes SET sp_chat=?,sp_mid=? WHERE sig=? AND local<>'' AND revoked=0",
                       (sp["chat"],sp["mid"],order.signature))
            lengths = {n["hours"] for n in [sp,*work] if n["hours"]}
            if len(lengths)!=1:
                return
            hours = lengths.pop()
            key = f"sp:{sp['chat']}:{sp['mid']}"
            header = db.execute("SELECT * FROM ovn_orders WHERE order_key=?",(key,)).fetchone()
            start = _timestamp(order.start)
            end = start+hours*3600
            routes = {code:self.get_route(code) for code in shares}
            if None in routes.values() or len(set(routes.values()))!=len(routes):
                return
            ids = {}
            if header:
                if (header["duty_day"]!=duty_day(order.start).isoformat() or header["base_rm"]!=sum(shares.values())
                        or header["supplement_rm"]!=order.fee):
                    return
                # A repeat or late room copy may add a receipt, never overwrite an actual checkout or CC.
                members = db.execute("""SELECT b.id,b.code,b.target_chat FROM ovn_order_members m JOIN bookings b
                                         ON b.id=m.booking_id WHERE m.order_key=?""",(key,)).fetchall()
                if {r["code"]:r["target_chat"] for r in members}!=routes:
                    return
                ids = {r["code"]:r["id"] for r in members}
            else:
                if db.execute("SELECT 1 FROM joint_outcall_notes WHERE sig=? AND revoked=1 AND local<>''",
                              (order.signature,)).fetchone():
                    return
                if start < version:
                    return  # A late clarification alone cannot reconstruct completed visits.
                for code,room in routes.items():
                    originals = {n["mid"] for n in work if n["local"]==code}
                    rows = db.execute(f"""SELECT b.*, {IS_OVERNIGHT_BOOKING} AS overnight FROM bookings b
                          WHERE b.code=? AND b.starts<? AND b.ends>? AND (b.state IN {OCCUPIED} OR b.starts=?)""",
                          (code,end+OVERNIGHT_LEAD_SECONDS,start-OVERNIGHT_LEAD_SECONDS,start)).fetchall()
                    for r in rows:
                        if (r["ends"]<=start-OVERNIGHT_LEAD_SECONDS or
                                (r["starts"]>=end and not r["overnight"])):
                            continue
                        if r["source_chat"]!=room or r["source_message"] not in originals:
                            continue
                        if (code in ids or r["state"]!="sent" or r["overnight"] or r["starts"]!=start
                                or r["amount"]!=str(shares[code]) or r["ends"] not in (start+3600,end)
                                or db.execute("SELECT 1 FROM ordinary_visits WHERE booking_id=?",(r["id"],)).fetchone()):
                            return
                        ids[code]=r["id"]
                    if db.execute("SELECT 1 FROM availability_blocks WHERE code=? AND starts<? AND ends>?",
                                  (code,end,start-OVERNIGHT_LEAD_SECONDS)).fetchone():
                        return
                venue = next((n["venue"] for n in work if n["venue"]),sp["venue"])
                service = f"Outcall OVN {hours}H" + (f" {next(iter(sessions))}S" if sessions else "")
                if venue:
                    service += "；" + venue
                base = sum(shares.values())
                db.execute("INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?)",
                           (key,duty_day(order.start).isoformat(),sp["title"],sp["title"],service,base,order.fee,base+order.fee))
                for code,room in routes.items():
                    if code in ids:
                        db.execute("UPDATE bookings SET ends=? WHERE id=?",(end,ids[code]))
                    else:
                        ids[code]=db.execute("""INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,
                              target_chat,state) VALUES(0,(SELECT min(coalesce(min(source_message),0),0)-1 FROM bookings
                              WHERE source_chat=0),?,?,?,?,?,'sent')""",(code,start,end,str(shares[code]),room)).lastrowid
                    db.execute("INSERT INTO ovn_order_members VALUES(?,?)",(ids[code],key))
            for n in work:
                db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)",
                           (n["chat"],n["mid"],ids[n["local"]]))

    def _remember_work_original(self, db, key, order):
        # A pair can be held before its amount and venue are known. Later confirmation
        # fills those blanks, while preserving the originally booked date and time.
        db.execute("""INSERT INTO work_ovn_originals VALUES(?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(order_key) DO UPDATE SET
                        total=COALESCE(work_ovn_originals.total,excluded.total),
                        mode=COALESCE(work_ovn_originals.mode,excluded.mode),
                        venue=COALESCE(work_ovn_originals.venue,excluded.venue),
                        sessions=COALESCE(work_ovn_originals.sessions,excluded.sessions),
                        price_split=COALESCE(work_ovn_originals.price_split,excluded.price_split)""",
                   (key, *_overnight_match_fields(order)))

    def set_route(self, code, chat_id):
        with self._write() as db:
            db.execute(
                "INSERT INTO routes VALUES (?, ?) "
                "ON CONFLICT(code) DO UPDATE SET target=excluded.target",
                (_code(code), chat_id),
            )

    def get_route(self, code):
        with self._lock:
            row = self._db.execute(
                "SELECT target FROM routes WHERE code=?", (_code(code),)
            ).fetchone()
            return row["target"] if row else None

    def work_codes(self, chat_id):
        with self._lock:
            return [row["code"] for row in self._db.execute(
                "SELECT code FROM routes WHERE target=? ORDER BY code", (chat_id,))]

    def different_room_order(self, message):
        """Read the slot from a single ordinary order posted in a different worker's room."""
        chat = message["chat"]["id"]
        text = (message.get("text") or message.get("caption") or "").strip()
        if not text or _NONBOOKING.search(text) or not _direct_worker_author(message) or self.is_roster_feed(chat):
            return None
        line = _ordinary_work_line(text, posted=message["date"])
        explicit = _EXPLICIT_BOOKING.fullmatch(text)
        if explicit:
            line = f"{explicit['code']} {explicit['clock']} {explicit['price']} {explicit['duration'] or ''}".strip()
        header = _HEADER.fullmatch(line or "")
        if not header or not _LOOKS_LIKE_ORDER.match(header["body"]):
            return None
        written = header["code"].upper()
        codes = self.work_codes(chat)
        if len(codes) != 1 or codes[0] == written or not (written.isdigit() or self.get_route(written) is not None):
            return None
        try:
            order = parse_order(line, datetime.fromtimestamp(message["date"], MYT), room_code=codes[0])
        except OrderError:
            return None
        return order if order and not order.overnight else None

    def checkin_alias_known(self, chat, code, sender, phrase, signal, mid):
        with self._lock:
            return self._db.execute("""SELECT 1 FROM worker_checkin_aliases
                WHERE chat=? AND code=? AND sender=? AND phrase=? AND learned_mid<? AND (bare_ok OR ?!='in')""",
                (chat,code,sender,phrase,mid,signal)).fetchone() is not None

    def note_possible_checkin(self, message, code, phrase, signal):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        sender, topic = message["from"]["id"], source_topic(message) or 0
        reply = message.get("reply_to_message") or {}
        ref = reply.get("message_id") if reply.get("chat", {}).get("id") == chat and (source_topic(reply) or 0) == topic else None
        with self._write() as db:
            # A price-shaped report, a native reply to an active reservation, or an
            # imminent ordinary booking gives a short unknown word booking context.
            if signal == "in":
                if ref:
                    if not any(r["state"] == "sent" and r["code"] == code and r["ends"] > posted
                               for r in self._work_reply_candidates(db, chat, ref)):
                        return False
                elif not db.execute("""SELECT 1 FROM bookings b WHERE b.target_chat=? AND b.code=?
                        AND b.state='sent' AND b.starts BETWEEN ? AND ? AND b.ends>?
                        AND NOT EXISTS (SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id) LIMIT 1""",
                        (chat,code,posted-900,posted+900,posted)).fetchone():
                    return False
            db.execute("DELETE FROM worker_checkin_prompts WHERE posted<?", (posted-30*86400,))
            recent = db.execute("""SELECT 1 FROM worker_checkin_prompts WHERE chat=? AND code=? AND sender=?
                AND phrase=? AND posted BETWEEN ? AND ? LIMIT 1""", (chat,code,sender,phrase,posted-600,posted)).fetchone()
            added = db.execute("""INSERT OR IGNORE INTO worker_checkin_prompts
                (chat,mid,code,topic,sender,phrase,signal,posted,original_ref) VALUES(?,?,?,?,?,?,?,?,?)""",
                (chat,mid,code,topic,sender,phrase,signal,posted,ref)).rowcount
            return bool(added and not recent)

    def verify_personal_checkin(self, message, original, code, phrase, signal, *, checkout=False, explicit=False):
        chat, sender = message["chat"]["id"], message["from"]["id"]
        mid, posted = original["message_id"], original["date"]
        with self._write() as db:
            prompt = db.execute("""SELECT * FROM worker_checkin_prompts WHERE chat=? AND mid=? AND code=?
                AND sender=? AND topic=? AND phrase=? AND signal=? AND posted=?""",
                (chat,mid,code,sender,source_topic(message) or 0,phrase,signal,posted)).fetchone()
            if not prompt and not explicit:
                return None
            if checkout:
                db.execute("UPDATE worker_checkin_prompts SET checked_out=1 WHERE chat=? AND mid=?", (chat,mid))
                corroborated = db.execute("""SELECT 1 FROM worker_checkin_prompts WHERE chat=? AND code=? AND sender=?
                    AND phrase=? AND checked_out=1 AND posted BETWEEN ? AND ?
                    GROUP BY chat HAVING COUNT(DISTINCT signal)>=2 OR COUNT(DISTINCT date(posted,'unixepoch','+5 hours'))>=2""", (chat,code,sender,phrase,posted-30*86400,posted)).fetchone()
                if not corroborated:
                    return None
            db.execute("""INSERT INTO worker_checkin_aliases(chat,code,sender,phrase,learned_mid,bare_ok)
                VALUES(?,?,?,?,?,?) ON CONFLICT(chat,code,sender,phrase) DO UPDATE
                SET bare_ok=MAX(bare_ok,excluded.bare_ok)""",
                (chat,code,sender,phrase,message["message_id"],not checkout))
            return {"reference": prompt["original_ref"] if prompt else None}

    def track_order_input(self, message):
        text = (message.get("text") or message.get("caption") or "").strip()
        if not text or len(text)>1500 or not _sp_original(message):
            return
        chat, mid, posted = message["chat"]["id"], message["message_id"], message.get("date")
        control = bool(re.fullmatch(r"(?:(?:cc|cancel)(?:\s+(?:ka|kha))?|取消|out(?:\s*\d+)?)",text,_FLAGS))
        if message.get("edit_date"):
            # Even an edit to a question or cancellation invalidates the old intake text.
            with self._write() as db:
                db.execute("""UPDATE booking_intake SET body=?,revision=?,status='seen'
                    WHERE chat=? AND mid=? AND revision<?""",
                    (text, message["edit_date"], chat, mid, message["edit_date"]))
        if not posted or text.startswith("/") or (not control and _NONBOOKING.search(text)):
            return
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        topic = source_topic(message)
        candidates = set(re.findall(r"(?<![\w])(?:[0-9]{3}|MM)(?![\w])", text.upper(), _FLAGS))
        signal = _historical_work_signal(text) or _canonical_work_checkin(text)
        dispatch = re.match(r"^(?:(?:[0-9]{3}|MM)\s+)?(?:now send|send now|现在送|现在派车)",text,_FLAGS)
        room = self.work_codes(chat)
        context_candidate = len(room)==1 and (_MIRROR_CHANGE.fullmatch(text) or _room_dispatch_patch(text,room[0],posted) is not None)
        receipt = len(room) == 1 and bool(re.search(r"(?im)^\s*[\w-]+(?:[ +/]+[\w-]+)*\s+in\s*$", text))
        if not receipt and not context_candidate and not control and not signal and not dispatch and (not candidates or not re.search(
                r"now|send|book|ovn|incall|outcall|mirror|\brm\s*\d|\d\s*(?:[ap]m|hrs?|hour|min|shot|session|分钟|分鐘|次|s\b)|"
                r"[0-9][.:][0-9]|现在送|包夜|小时|过夜|预约|派车|派車",text,_FLAGS)):
            return
        sp = self.is_ovn_source(chat, topic)
        if not sp and (len(room)!=1 or not _direct_worker_author(message,allow_quote=True)):
            return
        duty = set(self.read_duty(date.fromisoformat(day)) or ())
        codes = sorted(candidates & duty) if sp else [room[0]] if room[0] in duty else []
        if not codes or (not sp and not context_candidate and not control and not signal and not dispatch and not candidates.intersection(room)):
            return
        revision = message.get("edit_date") or posted
        with self._write() as db:
            db.execute("""INSERT INTO booking_intake(chat,mid,topic,posted,revision,day,code,source,body,reply_mid)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET revision=excluded.revision,
                body=excluded.body,status='seen' WHERE booking_intake.revision<excluded.revision""",
                (chat,mid,topic or 0,posted,revision,day,"/".join(codes),"sp" if sp else "room",text,(message.get("reply_to_message") or {}).get("message_id")))

    def _room_number_anchor(self, db, chat, topic, mid, posted, target):
        if target:
            ref = target["message_id"]
            booked = self._routed_work_reply(self._work_reply_candidates(db,chat,ref,include_retimes=True),chat)
            if booked:
                return ref, booked["id"]
            part = db.execute("""SELECT d.mid,d.booking_id FROM room_dispatch_parts p JOIN room_dispatches d
                ON d.chat=p.chat AND d.mid=p.root WHERE p.chat=? AND p.mid=? AND d.topic=?""",
                (chat,ref,topic)).fetchone()
            if part:
                return tuple(part)
            # Keep the explicit original as the anchor even if intake has not scheduled it yet.
            return ref, None
        # In ordinary conversation link only a unique nearby order in this room and topic.
        candidates = db.execute("""SELECT b.target_message,b.id FROM bookings b
            WHERE b.target_chat=:chat AND b.state='sent' AND b.target_message<:mid AND b.ends>:posted AND
            (b.starts BETWEEN :posted-900 AND :posted+900 OR EXISTS (
                SELECT 1 FROM booking_intake i WHERE i.chat=:chat AND i.mid=b.target_message
                AND i.posted BETWEEN :posted-900 AND :posted)) AND
            coalesce((SELECT topic FROM booking_intake i WHERE i.chat=:chat AND i.mid=b.target_message),0)=:topic
            UNION SELECT d.mid,d.booking_id FROM room_dispatches d WHERE d.chat=:chat AND d.topic=:topic
            AND d.mid<:mid AND d.booking_id IS NULL AND d.closed=0 AND d.posted BETWEEN :posted-900 AND :posted
            AND d.expires>:posted LIMIT 2""",dict(chat=chat,topic=topic,mid=mid,posted=posted)).fetchall()
        return tuple(candidates[0]) if len(candidates)==1 else (None,None)

    def room_number_exchange(self, message):
        text = (message.get("text") or "").strip()
        question = _ROOM_NUMBER_QUESTION.fullmatch(text)
        number = re.fullmatch(r"[0-9]{1,8}",text)
        if not question and not number:
            return False
        chat, mid = message["chat"]["id"], message["message_id"]
        posted = message.get("date")
        topic = source_topic(message) or 0
        if (not posted or not _direct_worker_author(message,allow_quote=True) or len(self.work_codes(chat))!=1
                or self.is_roster_feed(chat) or self.is_ovn_source(chat,topic or None)):
            return False
        target = message.get("reply_to_message") or {}
        if target and (target.get("chat",{}).get("id")!=chat or (source_topic(target) or 0)!=topic
                       or not 0<target.get("message_id",0)<mid):
            return False
        with self._write() as db:
            if question:
                order, bid = self._room_number_anchor(db,chat,topic,mid,posted,target)
                db.execute("""INSERT OR IGNORE INTO room_number_questions VALUES(?,?,?,?,?,?)""",
                           (chat,mid,topic,posted,order,bid))
                return True
            revision = message.get("edit_date") or posted
            previous = db.execute("SELECT revision FROM room_number_answers WHERE chat=? AND mid=?",(chat,mid)).fetchone()
            if previous:
                if revision>previous[0]:
                    db.execute("UPDATE room_number_answers SET room=?,revision=? WHERE chat=? AND mid=?",
                               (text,revision,chat,mid))
                return True
            if target:
                ref = target["message_id"]
                asked = db.execute("SELECT * FROM room_number_questions WHERE chat=? AND mid=? AND topic=?",
                                   (chat,ref,topic)).fetchone()
                if not asked:
                    if not _ROOM_NUMBER_QUESTION.fullmatch((target.get("text") or "").strip()):
                        return False
                    order,bid = self._room_number_anchor(db,chat,topic,ref,target.get("date") or posted,
                                                         target.get("reply_to_message"))
                    db.execute("INSERT OR IGNORE INTO room_number_questions VALUES(?,?,?,?,?,?)",
                               (chat,ref,topic,target.get("date") or posted,order,bid))
                else:
                    order,bid = asked["order_mid"],asked["booking_id"]
            else:
                asks = db.execute("""SELECT q.* FROM room_number_questions q WHERE q.chat=? AND q.topic=?
                    AND q.mid<? AND q.posted BETWEEN ? AND ? AND NOT EXISTS (
                        SELECT 1 FROM room_number_answers a WHERE a.chat=q.chat AND a.question_mid=q.mid)
                    AND NOT EXISTS (SELECT 1 FROM booking_intake i WHERE i.chat=q.chat AND i.topic=q.topic
                        AND i.mid>q.mid AND i.mid<? AND (EXISTS (SELECT 1 FROM bookings b WHERE b.target_chat=i.chat
                        AND b.target_message=i.mid) OR EXISTS (SELECT 1 FROM room_dispatches d WHERE d.chat=i.chat
                        AND d.mid=i.mid))) ORDER BY q.mid DESC LIMIT 2""",(chat,topic,mid,posted-300,posted,mid)).fetchall()
                if not asks:
                    return False
                ref,order,bid = (asks[0]["mid"],asks[0]["order_mid"],asks[0]["booking_id"]) if len(asks)==1 else (None,None,None)
            db.execute("INSERT INTO room_number_answers VALUES(?,?,?,?,?,?,?,?)",
                       (chat,mid,topic,ref,order,bid,text,revision))
            return True

    def untimed_room_dispatches(self, instant, *, paid_only=False):
        stamp=_timestamp(instant)
        with self._lock:
            return self._db.execute("""SELECT DISTINCT d.code,o.flags FROM room_dispatches d
                JOIN routes r ON r.code=d.code AND r.target=d.chat
                LEFT JOIN duty_overnight o ON o.code=d.code AND o.day=d.day WHERE d.day=?
                AND d.closed=0 AND d.booking_id IS NULL AND d.posted<=? AND d.expires>?
                AND (NOT ? OR json_extract(d.fields,'$.collection') IS NOT NULL)""",
                (duty_day(instant).isoformat(),stamp,stamp,paid_only)).fetchall()

    def context_dispatch(self, message, *, create=False, recover=False):
        """Resolve updates against a room, topic and native message identity before scheduling."""
        chat, mid = message["chat"]["id"], message["message_id"]
        posted = message.get("date")
        if not posted or (not recover and not _direct_worker_author(message)) or self.is_roster_feed(chat):
            return False
        topic = source_topic(message) or 0
        codes = self.work_codes(chat)
        if len(codes)!=1 or self.is_ovn_source(chat, topic or None):
            return False
        code = codes[0]
        text = (message.get("text") or message.get("caption") or "").strip()
        target = message.get("reply_to_message") or {}
        if target and (target.get("chat",{}).get("id")!=chat or (source_topic(target) or 0)!=topic):
            return False
        sender = message["from"]["id"]
        rev = message.get("edit_date") or posted
        day = duty_day(datetime.fromtimestamp(posted, MYT))
        ref = target.get("message_id")
        with self._write() as db:
            part = db.execute("SELECT * FROM room_dispatch_parts WHERE chat=? AND mid=?", (chat,mid)).fetchone()
            if not part and text.isdecimal() and self.mirror_copy(chat,mid,topic):
                return True
            seq = message.get("_update_id",0)
            if part and (part["revision"],part["seq"])>=(rev,seq):
                return True
            root = part["root"] if part else None
            if not root and ref:
                ref_part = db.execute("SELECT root FROM room_dispatch_parts WHERE chat=? AND mid=?", (chat,ref)).fetchone()
                if not ref_part:
                    ref_part=db.execute("SELECT mid FROM room_dispatches WHERE chat=? AND topic=? AND prompt=?",
                                        (chat,topic,ref)).fetchone()
                root = ref_part[0] if ref_part else None
            if ref and not root:
                proposal = (target.get("text") or "").strip()
                if (create and not part and _direct_worker_author(target) and not target.get("edit_date")
                        and _direct_worker_author(message) and target.get("date") and 0<ref<mid
                        and duty_day(datetime.fromtimestamp(target["date"],MYT))==day
                        and target["from"]["id"]!=sender
                        and re.fullmatch(r"(?:ok(?:ay)?(?: ka)?|可以(?:，?接这单)?|能接|可以接|接这单)",text,_FLAGS)
                        and re.search(r"客人|顾客|顧客|customer|booking",proposal,_FLAGS)
                        and re.search(r"(?:能接|可以接|能不能接|能接吗|can you take|can you accept)",proposal,_FLAGS)
                        and not re.search(r"取消|cancel|明天|tomorrow|若|如果",proposal,_FLAGS)):
                    return self.context_dispatch({**target,"text":"新单"},create=True)
                return False
            row = db.execute("SELECT * FROM room_dispatches WHERE chat=? AND mid=? AND topic=? AND code=?",
                             (chat,root,topic,code)).fetchone() if root else None
            if root and not row:
                return False
            if row and (row["closed"] or row["expires"]<=posted):
                return False
            checkin = _canonical_work_checkin(text) or (_historical_work_signal(text) or (None,None))[0]
            checkin = bool(checkin and checkin.startswith("in"))
            cancel = bool(_WAIT_CANCEL.fullmatch(text))
            arrived = bool(row and ref and _room_arrival_cue(message))
            patch = _room_dispatch_patch(text,code,posted,linked=bool(row))
            if not row and not (part or ref or recover):
                follow = _room_dispatch_patch(text,code,posted,linked=True)
                if follow or checkin or cancel:
                    choices = db.execute("""SELECT * FROM room_dispatches WHERE chat=? AND topic=? AND code=?
                        AND (booking_id IS NULL OR EXISTS(SELECT 1 FROM bookings b WHERE b.id=room_dispatches.booking_id AND b.state='sent' AND b.ends>?))
                        AND closed=0 AND expires>? AND posted<=? AND mid<? AND
                        ((sender=? AND posted>=?) OR (booking_id IS NULL AND ?))
                        ORDER BY mid DESC LIMIT 3""",(chat,topic,code,posted,posted,posted,mid,sender,posted-900,checkin)).fetchall()
                    if len(choices)==1:
                        candidate=choices[0]
                        previous=json.loads(candidate["fields"])
                        if (checkin or cancel) and candidate["booking_id"] is None:
                            # Explicit references win if there is another live appointment nearby.
                            busy=db.execute("SELECT 1 FROM bookings WHERE code=? AND state='sent' AND starts<=? AND ends>?",
                                            (code,posted+900,posted)).fetchone()
                            if not busy:
                                row=candidate
                        elif follow and (not patch or (text.isdecimal() and "price" not in previous) or (candidate["booking_id"] is None and not _DISPATCH_LANGUAGE.match(text)
                                and not re.search(rf"(?<!\w){re.escape(code)}(?!\w)",text,_FLAGS))) and any(k not in previous for k in follow) and all(
                                k not in previous or previous[k]==v for k,v in follow.items()):
                            row,patch=candidate,follow
            if row:
                root=row["mid"]
                if cancel and not row["booking_id"]:
                    db.execute("UPDATE room_dispatches SET closed=1 WHERE chat=? AND mid=?", (chat,root))
                    return True
                if arrived and "collection" in json.loads(row["fields"]):
                    return False  # Arrival does not start a prepaid overnight stay.
                if (checkin or arrived) and not row["booking_id"]:
                    patch={"starts": posted//60*60}
                if patch is None:
                    return False
            elif not create or patch is None or message.get("edit_date") or checkin or cancel:
                return False
            else:
                original_line = _ordinary_work_line(text, posted=posted)
                header = _HEADER.fullmatch(original_line) if original_line else None
                if header and _BODY.fullmatch(header["body"]):
                    return False  # Already supported by the ordinary booking and revision handlers.
                root=mid
                if self.lookup(chat,mid) or db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=? AND (booking_id IS NOT NULL OR ?)",
                                                       (chat,mid,"collection" not in patch)).fetchone():
                    return False
                if recover and text.isdecimal():
                    # Legacy intake did not retain authors or numeric-message context.
                    return False
                if recover and "starts" not in patch and "collection" not in patch and db.execute(
                        "SELECT 1 FROM booking_intake WHERE chat=? AND mid>? LIMIT 1",(chat,mid)).fetchone():
                    return False
                if recover and "collection" in patch:
                    later = db.execute("""SELECT body,reply_mid FROM booking_intake WHERE chat=? AND topic=?
                        AND mid>? AND day=? ORDER BY mid""",(chat,topic,mid,day.isoformat()))
                    for entry in later:
                        note=entry["body"].strip()
                        if (_canonical_work_checkin(note) or _historical_work_signal(note)
                                or _WAIT_CANCEL.fullmatch(note) or _DRIVER_COLLECTION.fullmatch(note)):
                            return False
                        if entry["reply_mid"]==mid and not re.fullmatch(
                                r"(?:去哪里|去哪裡|where(?: to)?)[?？]?|[0-9]{3}\s+[0-9.:]+\s*[ap]m\s+"
                                r"[0-9]{1,6}\s+[A-Za-z][A-Za-z0-9 \-]{1,80}",note,_FLAGS):
                            return False
                    cancelled=db.execute("SELECT 1 FROM work_cancel_events WHERE chat=? AND message_id>? LIMIT 1",
                                         (chat,mid)).fetchone()
                    if cancelled:
                        return False
                elif recover and db.execute("""SELECT 1 FROM work_cancel_events WHERE chat=? AND message_id>?
                        UNION ALL SELECT 1 FROM booking_intake WHERE chat=? AND mid>? AND
                        (reply_mid=? OR lower(trim(body)) IN ('cc','cancel','取消')) LIMIT 1""",(chat,mid,chat,mid,mid)).fetchone():
                    return False
                expires=_timestamp(datetime.combine(day+timedelta(days=1),time(3),MYT))
                db.execute("INSERT INTO room_dispatches(chat,mid,topic,code,sender,posted,day,expires,fields) VALUES(?,?,?,?,?,?,?,?,?)",
                           (chat,mid,topic,code,sender,posted,day.isoformat(),expires,"{}"))
            db.execute("""INSERT INTO room_dispatch_parts VALUES(?,?,?,?,?,?) ON CONFLICT(chat,mid)
                DO UPDATE SET revision=excluded.revision,seq=excluded.seq,fields=excluded.fields""",
                (chat,mid,root,rev,seq,json.dumps(patch,ensure_ascii=False)))
            fields={}
            for item in db.execute("SELECT fields FROM room_dispatch_parts WHERE chat=? AND root=? ORDER BY mid",(chat,root)):
                fields.update(json.loads(item[0]))
            db.execute("UPDATE room_dispatches SET fields=? WHERE chat=? AND mid=?",
                       (json.dumps(fields,ensure_ascii=False),chat,root))
            if "starts" in fields and not (fields.get("overnight") and "hours" not in fields):
                self._schedule_context_dispatch(db,chat,root,topic,code,fields,row,posted)
            # The normal check-in handler must still register actual attendance.
            if arrived:
                self.scheduled_arrival({**message,"reply_to_message":{**target,"message_id":root}})
            return not checkin

    def _schedule_context_dispatch(self, db, chat, root, topic, code, fields, row, posted):
        start=datetime.fromtimestamp(fields["starts"],MYT)
        hours=int(fields.get("hours",1))
        price=fields.get("price","")
        fee=int(fields.get("fee",0))
        total=str(int(price)+fee) if price else ""
        is_ovn=fields.get("overnight",False) or (hours>=6 and _crosses_duty_close(start,hours))
        key=f"work:{chat}:{root}"
        bid=row["booking_id"] if row else None
        if not bid:
            if is_ovn and price:
                agent=fields.get("agent","未注明")
                service=_dispatch_service(fields)
                result=self.record_work_overnight(chat,root,WorkOvernight(code,agent,start,hours*60,service,int(price),fee))
                receipt=db.execute("SELECT booking_id FROM work_ovn_receipts WHERE chat=? AND message_id=?",(chat,root)).fetchone()
                if receipt and receipt[0]:
                    db.execute("UPDATE room_dispatches SET booking_id=? WHERE chat=? AND mid=?",(receipt[0],chat,root))
                return
            result=self.reserve(chat,root,code,start,hours*60,total,topic=topic,
                                work_confirmed=True,room_priority=True,posted=posted)
            if not result.booking or result.status not in {"new","matched","duplicate"}:
                return
            bid=result.booking.id
            db.execute("UPDATE room_dispatches SET booking_id=? WHERE chat=? AND mid=?",(bid,chat,root))
        else:
            active=db.execute("""SELECT * FROM bookings WHERE id=? AND state='sent'
                """,(bid,)).fetchone()
            if not active:
                return
            checked=db.execute("""SELECT 1 FROM ordinary_visits WHERE booking_id=?
                UNION ALL SELECT 1 FROM booking_attendance WHERE booking_id=?""",(bid,bid)).fetchone()
            if checked:
                if price and not active["amount"]:
                    db.execute("UPDATE bookings SET amount=? WHERE id=?",(total,bid))
                if not is_ovn:
                    return
                start=datetime.fromtimestamp(active["starts"],MYT)
            begin=fields["starts"]
            if not checked and (active["starts"],active["ends"],active["amount"])!=(begin,begin+hours*3600,total):
                db.execute("UPDATE bookings SET starts=?,ends=?,amount=? WHERE id=?",(begin,begin+hours*3600,total,bid))
        if not is_ovn:
            return
        agent=fields.get("agent","未注明")
        if not price:
            db.execute("INSERT OR IGNORE INTO pending_ovn_pair_members VALUES(?,?,?,?)",
                       (bid,key,duty_day(start).isoformat(),agent))
            return
        service=_dispatch_service(fields)
        order=WorkOvernight(code,agent,start,hours*60,service,int(price),fee)
        db.execute("DELETE FROM pending_ovn_pair_members WHERE booking_id=? AND order_key=?",(bid,key))
        db.execute("""INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(order_key) DO UPDATE SET
            duty_day=excluded.duty_day,agent=excluded.agent,service=excluded.service,base_rm=excluded.base_rm,
            supplement_rm=excluded.supplement_rm,total_rm=excluded.total_rm""",
            (key,duty_day(start).isoformat(),agent,"worker group",service,int(price),fee,int(total)))
        db.execute("INSERT OR IGNORE INTO ovn_order_members VALUES(?,?)",(bid,key))
        db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)",(chat,root,bid))
        self._remember_work_original(db,key,order)

    def restore_future_room_slots(self, now, *, recent=False):
        """Reconcile eligible originals on startup and during routine board refresh."""
        posted_filter = " AND i.posted BETWEEN ? AND ?" if recent else ""
        params = (duty_day(now).isoformat(),)
        if recent:
            stamp = int(now.timestamp())
            params += (stamp - 3 * 3600, stamp - 5)
        with self._lock:
            rows = self._db.execute("""SELECT i.*, w.message_id AS rejected_mid
                FROM booking_intake i LEFT JOIN work_ovn_receipts w ON w.chat=i.chat AND w.message_id=i.mid
                WHERE i.day=? AND i.source='room' AND i.revision=i.posted AND i.reply_mid IS NULL
                  AND NOT EXISTS(SELECT 1 FROM room_dispatch_parts c WHERE c.chat=i.chat AND c.mid=i.mid)
                  AND w.booking_id IS NULL AND NOT EXISTS (SELECT 1 FROM bookings b
                    WHERE b.source_chat=i.chat AND b.source_message=i.mid)""" + posted_filter, params).fetchall()
        for row in rows:
            if self.work_codes(row["chat"]) != [row["code"]]:
                continue
            patch = _room_dispatch_patch(row["body"],row["code"],row["posted"])
            if patch is not None:
                start_stamp=patch.get("starts")
                still_open=(start_stamp is not None and start_stamp>_timestamp(now)) or (
                    start_stamp is None and row["posted"]<=_timestamp(now)-5 and
                    ("collection" in patch or row["posted"]>_timestamp(now)-900))
                if still_open and self.context_dispatch({
                        "chat":{"id":row["chat"],"type":"supergroup"},"message_id":row["mid"],
                        "date":row["posted"],"text":row["body"],"from":{"id":0},
                        "is_topic_message":bool(row["topic"]),"message_thread_id":row["topic"]},create=True,recover=True):
                    if "collection" in patch:
                        print(f"Recovered native OVN dispatch code={row['code']} mid={row['mid']}", flush=True)
                    continue
            try:
                order = _shared_room_slot(row["body"], row["code"], row["posted"])
                menu = _menu_booking(row["body"],row["posted"])
                order = order or menu
                relative = _relative_room_line(_work_order_lines(row["body"]), row["posted"])
                if recent and not relative:
                    continue
                if not order and (relative or row["rejected_mid"] is not None or _stacked_room_order(row["body"])):
                    line = relative or _ordinary_work_line(row["body"], posted=row["posted"])
                    order = parse_order(line, datetime.fromtimestamp(row["posted"], MYT)) if line else None
            except OrderError:
                continue
            if order and order.code == row["code"] and not order.overnight and (
                    order.start > now or ((relative or menu) and now < order.start + timedelta(seconds=CHECKIN_GRACE_SECONDS))):
                self.reserve(row["chat"], row["mid"], order.code, order.start, order.minutes, order.amount,
                             work_confirmed=True, room_priority=True, recover=True, posted=row["posted"], topic=row["topic"])

    def replay_room_receipts(self, day, code, order_minute, payment_minute):
        chat = self.get_route(code)
        with self._write() as db:
            rows = db.execute("""SELECT * FROM booking_intake WHERE source='room' AND day=? AND code=?
                               AND chat=? ORDER BY posted,mid""", (day, code, chat)).fetchall()
            originals = []
            payments = []
            for row in rows:
                posted = datetime.fromtimestamp(row["posted"], MYT)
                minute = posted.strftime("%H:%M")
                if minute == order_minute and not _NONBOOKING.search(row["body"]):
                    order = _receipt_overnight([v.strip() for v in row["body"].splitlines() if v.strip()], posted)
                    if order and order.code == code:
                        originals.append((row, order))
                elif minute == payment_minute and row["posted"] == row["revision"]:
                    payments.append(row)
            result = "missing" if not originals else "ambiguous"
            matched = False
            if len(originals) == 1:
                row, order = originals[0]
                result = self.record_work_overnight(chat, row["mid"], order)
                if result in ("recorded", "duplicate"):
                    for pay in payments:
                        if pay["topic"] != row["topic"]:
                            continue
                        message = {"date":pay["posted"], "chat":{"id":chat}, "message_id":pay["mid"]}
                        if pay["reply_mid"]:
                            message["reply_to_message"] = {"chat":{"id":chat}, "message_id":pay["reply_mid"]}
                        matched = self._match_group_checkin(message, pay["body"]) or matched
            print(f"OVN receipt replay {day} {code}: order={result} payment_candidates={len(payments)} matched={bool(matched)}", flush=True)

    def retry_dispatch_intake(self, now):
        # Recover an interrupted, just-arrived dispatch only before another room event could supersede it.
        with self._lock:
            rows=self._db.execute("""SELECT * FROM booking_intake i WHERE source='room' AND status IN ('seen','review') AND notice=0 AND revision=posted
                AND posted BETWEEN ? AND ? AND NOT EXISTS (SELECT 1 FROM booking_intake j
                WHERE j.chat=i.chat AND j.mid>i.mid) AND NOT EXISTS (SELECT 1 FROM work_cancel_events c
                WHERE c.chat=i.chat AND c.message_id>i.mid) AND NOT EXISTS (
                SELECT 1 FROM work_outcalls o WHERE o.chat=i.chat AND o.original=i.mid)""",
                (int(now.timestamp())-120,int(now.timestamp())-5)).fetchall()
        for row in rows:
            match=_immediate_package(row["body"])
            if not match or match["code"].upper()!=row["code"]:
                continue
            sessions=match.groupdict().get("sessions")
            hours=int(match["hours"])
            service=f"Outcall {hours}H"+(f"{sessions}S" if sessions else "")+f"；{match['venue'].strip()}"
            self.queue_outcall(row["chat"],row["mid"],row["topic"],row["posted"],row["code"],
                               hours*60,int(match["base"]),int(match["fee"]),send_now=True,service=service)

    def reconcile_intake(self, now):
        day = duty_day(now).isoformat()
        with self._write() as db:
            # Compare the original message identity with durable records; a handler returning True is insufficient.
            rows=db.execute("""SELECT * FROM booking_intake WHERE day=?
                            ORDER BY posted,mid""",(day,)).fetchall()
            for row in rows:
                key = row["chat"],row["mid"]
                evidence=db.execute("""SELECT state FROM bookings WHERE source_chat=:c AND source_message=:m
                    UNION ALL SELECT b.state FROM work_ovn_receipts w JOIN bookings b ON b.id=w.booking_id
                        WHERE w.chat=:c AND w.message_id=:m
                    UNION ALL SELECT CASE WHEN cancelled THEN 'cancelled' ELSE 'sent' END FROM work_outcalls
                        WHERE chat=:c AND original=:m
                    UNION ALL SELECT 'sent' FROM ordinary_visits WHERE chat=:c AND (mid=:m OR checkout_mid=:m)
                    UNION ALL SELECT 'closed' FROM review_visit_signals v JOIN work_order_reviews r ON r.id=v.case_id
                        WHERE r.chat=:c AND v.checkout_mid=:m
                    UNION ALL SELECT 'closed' FROM work_cancel_events WHERE chat=:c AND message_id=:m
                    UNION ALL SELECT 'closed' FROM work_retime_events WHERE chat=:c AND message_id=:m AND applied=1
                    UNION ALL SELECT 'sent' FROM mirror_copies WHERE chat=:c AND mid=:m
                    UNION ALL SELECT 'closed' FROM mirror_offers WHERE chat=:c AND close_mid=:m
                    UNION ALL SELECT 'closed' FROM cc_trials WHERE chat=:c AND mid=:m
                    UNION ALL SELECT 'sent' FROM room_dispatch_parts WHERE chat=:c AND mid=:m
                    UNION ALL SELECT 'sent' FROM room_requests WHERE chat=:c AND mid=:m
                    UNION ALL SELECT 'source' FROM sp_ovn_evidence WHERE chat=:c AND mid=:m AND revoked=0 AND codes IS NOT NULL
                    UNION ALL SELECT 'source' FROM joint_outcall_notes WHERE chat=:c AND mid=:m AND revoked=0
                    UNION ALL SELECT 'waiting' FROM dispatch_questions WHERE chat=:c AND mid=:m AND done=0
                    UNION ALL SELECT 'closed' FROM dispatch_questions WHERE chat=:c AND mid=:m AND done=1
                    UNION ALL SELECT 'closed' FROM work_order_reviews WHERE chat=:c AND message_id=:m AND closed=1
                    LIMIT 1""",dict(c=key[0],m=key[1])).fetchone()
                status = evidence[0] if evidence else 'review'
                if status!=row["status"]:
                    db.execute("UPDATE booking_intake SET status=? WHERE chat=? AND mid=?",(status,*key))
            return db.execute("""SELECT * FROM booking_intake WHERE day=? AND status='review' AND notice=0
                AND retry_at<=? AND posted<=? ORDER BY posted,mid LIMIT 10""",
                (day,int(now.timestamp()),int(now.timestamp())-5)).fetchall()

    def dispatch_question(self, message, text):
        if not _direct_worker_author(message,allow_quote=True) or message.get("edit_date") or not message.get("date"):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        codes = self.work_codes(chat)
        if len(codes)!=1 or self.is_ovn_source(chat,source_topic(message)):
            return False
        code, topic = codes[0],source_topic(message) or 0
        reply = message.get("reply_to_message") or {}
        ref = reply.get("message_id") if reply.get("chat",{}).get("id")==chat else None
        with self._write() as db:
            row = db.execute("""SELECT * FROM dispatch_questions WHERE chat=? AND topic=? AND code=? AND done=0
                AND (mid=? OR prompt=?) AND last_mid<? AND expires>?""",(chat,topic,code,ref,ref,mid,posted)).fetchone() if ref else None
            if row:
                if text.strip().casefold() in ("cc","取消","cancel"):
                    db.execute("UPDATE dispatch_questions SET done=1 WHERE chat=? AND mid=?",(chat,row["mid"]))
                    return True
                venue,hours,base,fee = (row[k] for k in ("venue","hours","base","fee"))
                if not hours and (m:=re.fullmatch(r"(6|8|12)\s*(?:h|hrs?|hours?|小时|小時)",text,_FLAGS)):
                    hours=int(m[1])
                elif not venue and len(text)<=90 and not _NONBOOKING.search(text) and re.search(r"[^\W\d_]",text) and not _historical_work_signal(text) and not _canonical_work_checkin(text):
                    venue=text.strip()
                elif base is None and (m:=re.fullmatch(r"(?:rm\s*)?([1-9]\d{1,5})\s*\+\s*(\d{1,5})(?:\s*=\s*(\d{1,6}))?",text,_FLAGS)):
                    base,fee=int(m[1]),int(m[2])
                    if m[3] and base+fee!=int(m[3]):
                        return False
                else:
                    return False
                original,start=row["mid"],row["posted"]
            else:
                if _NONBOOKING.search(text) or _immediate_package(text):
                    return False
                partial=re.fullmatch(r"(?:([0-9]{3}|MM)\s+)?(?:now send|send now|现在送|现在派车)(?:\s*去)?"
                    r"(?:[ \t]+([^\n?？+=]{1,80}?))?(?:\s+(6|8|12)\s*(?:h|hours?|hrs?|小时))?"
                    r"(?:\s+([1-9]\d{1,5})\s*\+\s*(\d{1,5})(?:\s*=\s*(\d{1,6}))?)?",text,_FLAGS)
                if not partial or partial[1] and partial[1].upper()!=code:
                    return False
                if code not in (self.read_duty(duty_day(datetime.fromtimestamp(posted,MYT))) or []):
                    return False
                venue,hours=partial[2],int(partial[3]) if partial[3] else None
                if venue and not hours and (only_hours:=re.fullmatch(r"(6|8|12)\s*(?:hours?|hrs?|h|小时)",venue,_FLAGS)):
                    venue,hours=None,int(only_hours[1])
                if venue and (not any(ch.isalpha() for ch in venue) or re.search(r"\b(?:hold|if|don't|test|not|later|tomorrow)\b|不要|待定|明天",venue,_FLAGS)):
                    return False
                base,fee=(int(partial[4]),int(partial[5])) if partial[4] else (None,None)
                if partial[6] and base+fee!=int(partial[6]):
                    return False
                original,start=mid,posted
            question = _dispatch_question(hours, venue, base)
            if question:
                end=int(datetime.combine(duty_day(datetime.fromtimestamp(start,MYT))+timedelta(days=1),time(3),MYT).timestamp())
                db.execute("""INSERT INTO dispatch_questions(chat,mid,topic,code,posted,expires,venue,hours,base,fee,question,last_mid)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET venue=excluded.venue,hours=excluded.hours,
                    base=excluded.base,fee=excluded.fee,question=excluded.question,prompt=NULL,retry_at=0,last_mid=excluded.last_mid
                    WHERE dispatch_questions.done=0 AND excluded.last_mid>dispatch_questions.last_mid""",
                    (chat,original,topic,code,start,end,venue,hours,base,fee,question,mid))
                return True
            # Resolve the question and create its dispatch in one write transaction.
            stamp=start//60*60
            closing=int(datetime.combine(duty_day(datetime.fromtimestamp(start,MYT))+timedelta(days=1),time(3),MYT).timestamp())
            db.execute("""INSERT OR IGNORE INTO work_outcalls(chat,original,topic,posted,closing,code,minutes,base,fee,
                        departed,departure_mid,service) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (chat,original,topic,start,max(closing,stamp+hours*3600),code,hours*60,base,fee,stamp,original,
                        f"Outcall {hours}H；{venue}"))
            db.execute("INSERT OR IGNORE INTO work_outcall_events VALUES(?,?,?)",(chat,original,original))
            db.execute("UPDATE dispatch_questions SET done=1 WHERE chat=? AND mid=?",(chat,original))
            return True

    def flag_order_review(self, chat, mid, posted, group_code, foreign_code, *, topic=None):
        return self._record_order_review(chat, mid, posted, group_code, foreign_code, "wrong_room", topic)

    def flag_unbooked_review(self, chat, mid, posted, group_code, reason, *, topic=None, hold_hour=False):
        if reason not in {"unparsed", "conflict", "checkin", "shift"}:
            raise ValueError("Unknown booking review reason")
        return self._record_order_review(chat, mid, posted, group_code, "", reason, topic, hold_hour)

    def _record_order_review(self, chat, mid, posted, group_code, foreign_code, reason, topic, hold_hour=False,
                             hold_minutes=60, identity=None):
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        with self._write() as db:
            if reason != "wrong_room" and db.execute("""
                    SELECT 1 FROM bookings WHERE source_chat=? AND source_message=?
                    UNION ALL SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?
                      AND (booking_id IS NOT NULL OR ? NOT IN ('checkin','conflict')) LIMIT 1""",
                    (chat, mid, chat, mid, reason)).fetchone():
                return False
            inserted = db.execute(
                """INSERT INTO work_order_reviews(chat,message_id,day,posted,group_code,foreign_code,reason,hold_ends)
                   VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(chat,message_id) DO NOTHING""",
                (chat, mid, day, posted, group_code, foreign_code, reason, (posted // 60 * 60 + hold_minutes * 60) if hold_hour else None))
            if inserted.rowcount:
                db.execute("INSERT INTO work_review_alerts(case_id,topic) VALUES(?,?)", (inserted.lastrowid, topic))
                if hold_hour:
                    db.execute("UPDATE work_order_reviews SET closed=1, automatic_outcome='checkin_hold' WHERE id=?",
                               (inserted.lastrowid,))
                if identity:
                    db.execute("INSERT INTO review_visit_signals(case_id,sender,topic,job,amount) VALUES(?,?,?,?,?)",
                               (inserted.lastrowid, *identity))
            return bool(inserted.rowcount)

    def flag_checkin_review(self, message, code, text):
        signal = _canonical_work_checkin(text)
        numbered = _numbered_checkin(signal) if signal else None
        identity = (message["from"]["id"], source_topic(message) or 0,
                    numbered["job"] if numbered else None, numbered["amount"] if numbered else None)
        return self._record_order_review(message["chat"]["id"], message["message_id"], message["date"],
                                        code, "", "checkin", source_topic(message), bool(signal),
                                        message.get("_work_minutes", 60), identity if signal else None)

    def open_order_reviews(self, day):
        with self._lock:
            return self._db.execute("SELECT * FROM pending_work_order_reviews WHERE day=? ORDER BY posted,id",
                                    (day.isoformat(),)).fetchall()

    def link_reviewed_work_reply(self, message, order, owner):
        """After a successful correction, let replies to either native message find the booking."""
        original = message.get("reply_to_message") or {}
        chat, mid = message["chat"]["id"], message["message_id"]
        original_mid, posted = original.get("message_id"), original.get("date")
        if (not _can_record_work_reply(message, owner) or not _direct_worker_author(original)
                or original.get("edit_date") or message.get("edit_date")
                or original.get("chat", {}).get("id") != chat
                or type(original_mid) is not int or not 0 < original_mid < mid
                or type(posted) is not int or not 0 < posted <= message["date"]
                or source_topic(original) != source_topic(message)):
            return
        with self._write() as db:
            case = db.execute("""
                SELECT r.id FROM work_order_reviews r JOIN work_review_alerts a ON a.case_id=r.id
                WHERE r.chat=? AND r.message_id=? AND r.posted=? AND r.group_code=?
                  AND r.reason='unparsed' AND r.closed=0 AND a.topic IS ?""",
                (chat, original_mid, posted, order.code, source_topic(message))).fetchone()
            if not case or self.work_codes(chat) != [order.code]:
                return
            booking = self._routed_work_reply(self._work_reply_candidates(db, chat, mid), chat)
            start = _timestamp(order.start)
            if (not booking or booking["code"] != order.code or booking["state"] != "sent" or booking["overnight"]
                    or booking["starts"] != start or booking["ends"] != start + (order.minutes or 60) * 60
                    or not booking["amount"] or not order.amount or Decimal(booking["amount"]) != Decimal(order.amount)
                    or self.lookup(chat, original_mid) or self._work_reply_candidates(db, chat, original_mid)):
                return
            linked = db.execute("""INSERT INTO work_ovn_receipts(chat,message_id,booking_id) VALUES(?,?,?)
                                   ON CONFLICT(chat,message_id) DO NOTHING""", (chat, original_mid, booking["id"]))
            if linked.rowcount:
                db.execute("UPDATE work_order_reviews SET closed=1 WHERE id=?", (case["id"],))

    def archive_past_signals(self, day):
        # Keep evidence for history. Never invent a booking for an expired,
        # ambiguous message and never alter its availability interval.
        with self._write() as db:
            db.execute("DELETE FROM booking_intake WHERE day<?",((day-timedelta(days=14)).isoformat(),))

            db.execute("""UPDATE work_order_reviews SET closed=1, automatic_outcome='archived'
                          WHERE closed=0 AND day<?""", (day.isoformat(),))

    def close_order_review(self, case_id):
        with self._write() as db:
            return bool(db.execute("UPDATE work_order_reviews SET closed=1 WHERE id=? AND closed=0",
                                   (case_id,)).rowcount)

    def is_destination(self, chat_id):
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM routes WHERE target=? LIMIT 1", (chat_id,)
            ).fetchone() is not None

    def unbind(self, code):
        with self._write() as db:
            return db.execute(
                "DELETE FROM routes WHERE code=?", (_code(code),)
            ).rowcount == 1

    def set_staff_pause(self, code, start, end):
        """Set a one-off pause for an existing worker, independent of daily roster imports."""
        code, begin, finish = _code(code), _timestamp(start), _timestamp(end)
        if finish <= begin:
            raise ValueError("恢复接单时间须晚于暂停时间")
        with self._write() as db:
            if self.get_route(code) is None:
                raise ValueError("未绑定的工作编号")
            db.execute(
                "INSERT INTO staff_pauses(code,starts,ends) VALUES (?,?,?) "
                "ON CONFLICT(code,starts) DO UPDATE SET ends=excluded.ends", (code, begin, finish),
            )

    @staticmethod
    def _resolve_shift_review(db, reference, chat, code, day):
        if reference is not None:
            mid, posted, topic = reference
            db.execute("""UPDATE work_order_reviews SET closed=1
                          WHERE chat=? AND message_id=? AND posted=? AND group_code=? AND day=?
                            AND reason='shift' AND closed=0 AND EXISTS (
                                SELECT 1 FROM work_review_alerts a
                                WHERE a.case_id=work_order_reviews.id AND a.topic IS ?)""",
                       (chat, mid, posted, code, day, topic))

    def shift_dialogue(self, message):
        """Tie short answers to a room question. Clarifications never occupy a time slot."""
        text = (message.get("text") or "").strip()
        if (not text or not message.get("date") or message.get("edit_date")
                or not group(message) or not _direct_worker_author(message)):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        codes = self.work_codes(chat)
        if len(codes)!=1 or self.is_roster_feed(chat) or self.is_ovn_source(chat,topic or None):
            return False
        code = codes[0]
        day = duty_day(datetime.fromtimestamp(posted,MYT))
        key = (chat,topic,code)
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat",{}).get("id")!=chat or (source_topic(reply) or 1)!=(topic or 1)):
            return False
        ref = reply.get("message_id")
        is_question,target = _shift_question(message)
        clock = _answer_clock(text,day)
        parsed = parse_work_resume(text,posted)
        with self._write() as db:
            if is_question:
                db.execute("""INSERT INTO shift_questions VALUES(?,?,?,?,?,?,?,0)
                    ON CONFLICT(chat,topic,code) DO UPDATE SET mid=excluded.mid,posted=excluded.posted,
                    asker=excluded.asker,target=excluded.target,mixed=0 WHERE excluded.mid>shift_questions.mid""",
                           (*key,mid,posted,sender,target))
                return False

            pending = db.execute("""SELECT * FROM shift_clarifications WHERE chat=? AND topic=? AND code=?
                AND sender=? AND done=0 AND day=? AND expires>? AND mid<? ORDER BY mid DESC LIMIT 1""",
                (*key,sender,day.isoformat(),posted,mid)).fetchone()
            if pending and pending["prompt"] and (ref==pending["prompt"] or
                    (not reply and mid==pending["prompt"]+1)):
                until = pending["until"] if _CONTEXT_YES.fullmatch(text) else None
                if clock and clock[1] and not clock[4]:
                    until = int(clock[3][0].timestamp())
                if until is not None:
                    # Confirmation is a new report; business time is the explicitly agreed clock.
                    recorded = self._record_work_resume(db,chat,mid,posted,posted,until)
                    if recorded and pending["hour"] >= 0 and datetime.fromtimestamp(until,MYT).hour%12==pending["hour"]%12:
                        db.execute("""INSERT INTO shift_clock_habits VALUES(?,?,?,?,?,?,?)
                            ON CONFLICT(chat,code,sender,style,hour) DO UPDATE SET period=excluded.period,
                            learned=excluded.learned WHERE excluded.learned>shift_clock_habits.learned""",
                            (chat,code,sender,pending["style"],pending["hour"],
                             int(datetime.fromtimestamp(until,MYT).hour>=12),mid))
                    db.execute("UPDATE shift_clarifications SET done=1 WHERE chat=? AND mid=?", (chat,pending["mid"]))
                    db.execute("DELETE FROM shift_questions WHERE chat=? AND topic=? AND code=? AND mid<?", (*key,mid))
                    return True
                if _CONTEXT_NO.fullmatch(text) and pending["until"] is not None:
                    db.execute("""UPDATE shift_clarifications SET until=NULL,question=?,prompt=NULL,retry_at=0
                                  WHERE chat=? AND mid=?""", (_confirm_shift_text(None),chat,pending["mid"]))
                    return True

            question = db.execute("""SELECT * FROM shift_questions WHERE chat=? AND topic=? AND code=?
                AND mid<? AND posted BETWEEN ? AND ?""", (*key,mid,max(posted-1800,int(datetime.combine(day,time(3),MYT).timestamp())),posted)).fetchone()
            anchored, addressed = _shift_question(reply) if reply and _direct_worker_author(reply) else (False,0)
            anchored = (anchored and reply.get("from",{}).get("id")!=sender and addressed in (0,sender)
                        and 0 < (ref or 0) < mid and 0 <= posted-reply.get("date",0)<=1800
                        and duty_day(datetime.fromtimestamp(reply["date"],MYT))==day)
            contextual = bool(anchored or (not reply and question and question["asker"]!=sender
                                           and question["target"] in (0,sender)))
            if parsed and not parsed[1]:
                db.execute("UPDATE shift_clarifications SET done=1 WHERE chat=? AND topic=? AND code=? AND sender=? AND mid<? AND done=0", (*key,sender,mid))
                if contextual:
                    db.execute("DELETE FROM shift_questions WHERE chat=? AND topic=? AND code=? AND mid<?", (*key,mid))
                return False  # Normal report handler owns its original timestamp and edits.
            # An explicit original question addressed to another person cannot authorize a short reply.
            if reply and _shift_question(reply)[0] and not anchored and clock and clock[1]:
                return True
            if not clock or reply and not anchored:
                if question and not reply and not question["mixed"]:
                    db.execute("UPDATE shift_questions SET mixed=1 WHERE chat=? AND topic=? AND code=?",key)
                return False
            style,bare,h,options,ambiguous = clock
            habit = db.execute("""SELECT hour,period FROM shift_clock_habits WHERE chat=? AND code=? AND sender=?
                    AND style=? AND learned<? ORDER BY (hour=?) DESC,learned DESC LIMIT 1""",
                    (chat,code,sender,style,mid,h)).fetchone()
            convention = habit and habit["hour"]==h
            learned_phrase = bool(habit and not bare)
            if not contextual and not learned_phrase and not (_SHIFT_INTENT.search(text) and ambiguous):
                return False
            # A question addressed to this user or a previously identified room worker
            # can establish identity; an unaddressed group answer needs confirmation.
            known = (code,chat,sender) in self.numeric_checkin_scopes or bool(habit) or db.execute(
                "SELECT 1 FROM ordinary_visits WHERE chat=? AND code=? AND sender=? AND mid<? LIMIT 1",
                (chat,code,sender,mid)).fetchone()
            semantically_clear = bare or bool(habit)
            chosen = next((v for v in options if convention and int(v.hour>=12)==habit["period"]),options[0])
            clear_context = anchored or (contextual and not question["mixed"] and (known or question["target"]==sender))
            if (clear_context or (learned_phrase and not question)) and semantically_clear and (not ambiguous or convention):
                self._record_work_resume(db,chat,mid,posted,posted,int(chosen.timestamp()))
                db.execute("DELETE FROM shift_questions WHERE chat=? AND topic=? AND code=? AND mid<?", (*key,mid))
                return True
            if (anchored and self.shift_translator and not bare and not ambiguous
                    and not learned_phrase and _reply_to_opening_question(message)):
                return False  # Translate the actual answer before asking the same question again.
            self._queue_shift_confirmation(db,message,code,clock,chosen)
            return True

    @staticmethod
    def _queue_shift_confirmation(db,message,code,clock,chosen):
        chat,mid,posted = message["chat"]["id"],message["message_id"],message["date"]
        sender,topic = message["from"]["id"],source_topic(message) or 0
        key = chat,topic,code
        day = duty_day(datetime.fromtimestamp(posted,MYT))
        style,_,h,_,_ = clock
        if db.execute("""SELECT 1 FROM work_resume_updates WHERE chat=? AND code=? AND day=?
                      AND (message_id>? OR revision>?) LIMIT 1""", (chat,code,day.isoformat(),mid,message.get("edit_date") or posted)).fetchone():
            return
        db.execute("UPDATE shift_clarifications SET done=1 WHERE chat=? AND topic=? AND code=? AND sender=? AND mid<? AND done=0", (*key,sender,mid))
        db.execute("""INSERT OR IGNORE INTO shift_clarifications
            (chat,mid,topic,code,sender,day,posted,until,style,hour,question,expires)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (chat,mid,topic,code,sender,day.isoformat(),posted,int(chosen.timestamp()) if chosen else None,style,h,
             _confirm_shift_text(_slot_time(chosen,day) if chosen else None),
             min(posted+1800,int(datetime.combine(day+timedelta(days=1),time(3),MYT).timestamp()))))


    def enqueue_shift_translation(self,message):
        """Retain a candidate until its translation and resulting shift decision have been handled."""
        raw = _room_report_body(message.get("text") or "")
        if (not group(message) or not message.get("date") or not _direct_worker_author(message)
                or not raw or len(raw)>120 or _NON_SHIFT_TIME.search(raw)
                or (message.get("reply_to_message") and not _reply_to_opening_question(message))):
            return
        native = parse_work_resume(raw,message["date"])
        if native or _room_shift_report(raw, message["date"]) or _canonical_work_checkin(raw) or _delay_notice(raw)[0]:
            return
        clock = _answer_clock(raw,duty_day(datetime.fromtimestamp(message["date"],MYT)))
        clues = _SHIFT_INTENT.search(raw) or _DELAY_HINT.search(raw) or _SHIFT_TRANSLATION_HINT.search(raw)
        if not clues and not (clock and not clock[1] and sum(c.isalpha() for c in raw)>=3):
            return
        chat = message["chat"]["id"]
        codes = self.work_codes(chat)
        topic = source_topic(message) or 0
        if len(codes)!=1 or self.is_roster_feed(chat) or self.is_ovn_source(chat,topic or None):
            return
        mid,posted = message["message_id"],message["date"]
        version = message.get("edit_date") or posted
        data = {k:message[k] for k in ("text","message_id","date","edit_date","is_topic_message","message_thread_id") if k in message}
        data["answers_opening_question"] = _reply_to_opening_question(message)
        data["from"] = {k:message["from"][k] for k in ("id","language_code") if k in message["from"]}
        data["chat"] = {k:message["chat"][k] for k in ("id","type","title","is_forum") if k in message["chat"]}
        with self._write() as db:
            db.execute("""INSERT INTO shift_translation_jobs(chat,mid,code,version,payload,expires)
                VALUES(?,?,?,?,?,?) ON CONFLICT(chat,mid) DO UPDATE SET version=excluded.version,
                payload=excluded.payload,retry_at=0,expires=excluded.expires WHERE excluded.version>shift_translation_jobs.version""",
                (chat,mid,codes[0],version,json.dumps(data,ensure_ascii=False),
                 int(datetime.combine(duty_day(datetime.fromtimestamp(posted,MYT))+timedelta(days=1),time(3),MYT).timestamp())))

    def process_shift_translations(self, now, translate):
        stamp = int(now.timestamp())
        with self._write() as db:
            db.execute("DELETE FROM shift_translation_jobs WHERE expires<=?",(stamp,))
            jobs = db.execute("""SELECT * FROM shift_translation_jobs WHERE retry_at<=?
                                 ORDER BY version,mid LIMIT 8""",(stamp,)).fetchall()
        for job in jobs:
            key = job["chat"],job["mid"],job["version"]
            with self._write() as db:
                if not db.execute("""UPDATE shift_translation_jobs SET retry_at=? WHERE chat=? AND mid=?
                            AND version=? AND retry_at<=?""",(stamp+60,*key,stamp)).rowcount:
                    continue
            message = json.loads(job["payload"])
            raw = _room_report_body(message["text"])
            english = translate(raw)
            if not english:
                continue
            original = message["date"]
            day = duty_day(datetime.fromtimestamp(original,MYT))
            english = re.sub(r"\b([ap])\.\s*m\.", r"\1m", _room_report_body(english), flags=re.I)
            interpreted = parse_work_resume(english,original)
            if not interpreted:
                statement = _TRANSLATED_SHIFT.fullmatch(english)
                start = _resume_clock(statement["clock"], day) if statement else None
                if start is not None:
                    interpreted = int(start.timestamp()), False
            clock = _answer_clock(raw,day)
            with self._write() as db:
                if not db.execute("SELECT 1 FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key).fetchone():
                    continue
                if self.work_codes(job["chat"])!=[job["code"]]:
                    db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key)
                    continue
                if interpreted and not interpreted[1] and _meal_end(english,original) is None:
                    if clock is None:
                        chosen = datetime.fromtimestamp(interpreted[0],MYT)
                        style = ("spoken:"+raw.casefold(),False,chosen.hour,[chosen],True)
                        self._queue_shift_confirmation(db,message,job["code"],style,chosen)
                        db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key)
                        continue
                    candidate = next((v for v in clock[3] if int(v.timestamp())==interpreted[0]), None)
                    if candidate and not clock[4]:
                        self._record_work_resume(db,job["chat"],job["mid"],original,job["version"],interpreted[0])
                    else:
                        chosen = candidate or clock[3][0]
                        self._queue_shift_confirmation(db,message,job["code"],clock,chosen)
                    db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key)
                    continue
                if (((clock and message.get("answers_opening_question")) or _TRANSLATED_SHIFT_INTENT.search(english) or
                     (clock and (_WRITTEN_OPENING.search(raw) or
                                 (_SHIFT_INTENT.search(raw) and _SHIFT_INTENT.search(english)))))
                        and not _NON_SHIFT_TIME.search(english)
                        and not re.search(r"\b(?:she|he|they|you|your|her|his|their|finish(?:ed)?|end(?:ed)?|off duty)\b", english, re.I)):
                    style = clock or ("spoken:"+raw.casefold(),False,-1,[],True)
                    self._queue_shift_confirmation(db,message,job["code"],style,clock[3][0] if clock else None)
                    db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key)
                    continue
            # Use the established pause/return handlers with the original author and timestamp.
            self.translated_meal_break(message,lambda _:english)
            if _delay_notice(english)[0] or _BACK_NOW.fullmatch(_meal_text(english)):
                self.room_delay(message,english)
            with self._write() as db:
                db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version=?",key)

    def run_shift_translations(self, stopped):
        while not stopped.is_set():
            try:
                if self.shift_translator:
                    self.process_shift_translations(datetime.now(MYT),self.shift_translator)
            except Exception:
                log.exception("报班语言识别失败，将重试。")
            stopped.wait(2)

    def return_confirmation(self, message, text):
        chat, topic = message["chat"]["id"], source_topic(message) or 0
        mid, posted, sender = message["message_id"], message["date"], message["from"]["id"]
        question = _RETURN_QUESTION.fullmatch(text)
        if question:
            clock = _resume_clock(question[1], duty_day(datetime.fromtimestamp(posted, MYT)))
            if clock and clock.timestamp() > posted:
                with self._write() as db:
                    db.execute("""INSERT INTO return_questions VALUES(?,?,?,?,?,?)
                        ON CONFLICT(chat,topic) DO UPDATE SET mid=excluded.mid,sender=excluded.sender,
                        posted=excluded.posted,until=excluded.until WHERE excluded.mid>return_questions.mid""",
                        (chat,topic,mid,sender,posted,int(clock.timestamp())))
            return None
        if not re.fullmatch(r"can|yes|ok(?:ay)?", text, _FLAGS):
            return None
        with self._lock:
            row = self._db.execute("SELECT * FROM return_questions WHERE chat=? AND topic=?", (chat,topic)).fetchone()
        if row and row["sender"] != sender and row["mid"] < mid and 0 <= posted-row["posted"] <= 120:
            ref = (message.get("reply_to_message") or {}).get("message_id")
            if ref == row["mid"] or (ref is None and mid-row["mid"] <= 2):
                return row["until"]
        return None

    def pending_delay(self, code, instant):
        with self._lock:
            return self._db.execute("""SELECT starts FROM room_delays WHERE code=? AND pending=1
                AND starts<=? AND ends>? ORDER BY starts DESC LIMIT 1""", (code,instant,instant)).fetchone()

    def room_delay(self, message, text):
        if (not group(message) or not _direct_worker_author(message) or not message.get("date")
                or not text or len(text) > 150 or re.search(r"[?？\n]", text)):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        codes = self.work_codes(chat)
        if len(codes) != 1 or self.is_roster_feed(chat) or self.is_ovn_source(chat, source_topic(message)):
            return False
        code, topic, sender = codes[0], source_topic(message) or 0, message["from"]["id"]
        day = duty_day(datetime.fromtimestamp(posted, MYT))
        close = int(datetime.combine(day + timedelta(days=1), time(3), MYT).timestamp())
        notice, tail = _delay_notice(text)
        reply = message.get("reply_to_message") or {}
        ref = reply.get("message_id")
        key = (chat, code, day.isoformat(), topic, sender)
        with self._write() as db:
            previous = db.execute("""SELECT * FROM room_delays WHERE chat=? AND code=? AND day=?
                AND topic=? AND sender=? ORDER BY mid DESC LIMIT 1""", key).fetchone()
            if previous and previous["last_mid"] >= mid:
                return mid == previous["mid"] and notice
            if previous and previous["ends"] > posted // 60 * 60 and (ref is None or ref in (previous["mid"], previous["prompt"])):
                end = None
                checkin = _canonical_work_checkin(text)
                if checkin or _BACK_NOW.fullmatch(_meal_text(text)):
                    end = posted // 60 * 60
                elif previous["pending"] or (ref is not None and ref in (previous["mid"], previous["prompt"])):
                    end = _delay_answer(text, posted, previous["posted"])
                    if _WORK_SHIFT_END.fullmatch(text):
                        end = close
                if end is not None:
                    db.execute("""UPDATE room_delays SET pending=0, ends=?, last_mid=? WHERE chat=? AND mid=?""",
                               (max(previous["starts"], min(end,close)),mid,chat,previous["mid"]))
                    return not (checkin or _WORK_SHIFT_END.fullmatch(text))
            if not notice or ref is not None:
                return False
            until = _delay_answer(re.sub(r"^for ", "", tail), posted, posted) if tail else None
            if previous and previous["pending"] and until is None:
                return True
            if previous:
                db.execute("UPDATE room_delays SET ends=min(ends,?),last_mid=CASE WHEN pending=1 THEN 0 ELSE last_mid END,pending=0 WHERE chat=? AND mid=?",
                           (posted//60*60,chat,previous["mid"]))
            db.execute("""INSERT INTO room_delays(chat,mid,topic,sender,code,day,posted,starts,ends,pending,question,last_mid)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (chat,mid,topic,sender,code,day.isoformat(),posted,posted//60*60,
                min(until,close) if until is not None else close,int(until is None),DELAY_QUESTION,mid))
            return True

    def translated_meal_break(self, message, translate_to_english):
        """Use only the author's current text. Translations never become separate Telegram events."""
        raw = (message.get("text") or "").strip()
        posted = message.get("date")
        if (not posted or not raw or len(raw) > 100 or not group(message) or not _direct_worker_author(message)
                or raw.startswith("/") or re.search(r"[?？@/#=+\n]|(?<!\d)\d{5,}|https?:|\b(?:rm|booking|cash|customer)\b", raw, re.I)):
            return
        chat = message["chat"]["id"]
        codes = self.work_codes(chat)
        if len(codes) != 1 or self.is_roster_feed(chat) or self.is_ovn_source(chat, source_topic(message)):
            return
        if _room_shift_report(raw, posted) or self.room_delay(message, raw):
            return
        if parse_work_resume(raw, posted) is not None:
            return
        with self._lock:
            pending = self._db.execute("""SELECT 1 FROM room_delays WHERE chat=? AND sender=? AND topic=?
                AND mid<? AND ends>? AND pending=1""", (chat,message["from"]["id"],source_topic(message) or 0,
                message["message_id"],posted)).fetchone()
        if not pending and not (_DURATION_CLUE.search(raw) or _DELAY_HINT.search(raw)):
            return
        mid = message["message_id"]
        english = translate_to_english(raw)
        if not english:
            return
        if pending and self.room_delay(message, english):
            return
        until = _meal_end(english, posted)
        if until is not None:
            original_numbers = re.findall(r"\d+(?:[.,]\d+)?", unicodedata.normalize("NFKC", raw))
            rendered_length = _meal_number(_MEAL_BREAK.fullmatch(_meal_text(english))["length"])
            if original_numbers and (len(original_numbers) != 1 or
                                     Decimal(original_numbers[0].replace(",", ".")) != rendered_length):
                self.room_delay(message, "meal break")
                return
            self.record_work_resume(chat, mid, posted, message.get("edit_date") or posted, until)
        else:
            self.room_delay(message, english)

    def record_work_resume(self, chat, mid, posted, revision, until, *, reply_mid=None,
                           short=False, adopt_manual=False, review_reference=None, report_day=None, day_off=False):
        """Apply a worker's latest report. Revisions preserve time preceding their arrival."""
        with self._write() as db:
            return self._record_work_resume(db, chat, mid, posted, revision, until, reply_mid=reply_mid,
                                            short=short, adopt_manual=adopt_manual, review_reference=review_reference,
                                            report_day=report_day, day_off=day_off)

    def _record_work_resume(self, db, chat, mid, posted, revision, until, *, reply_mid=None,
                            short=False, adopt_manual=False, review_reference=None, report_day=None, day_off=False):
        source_day = duty_day(datetime.fromtimestamp(posted, MYT))
        day = report_day or source_day
        if revision < posted or not source_day <= duty_day(datetime.fromtimestamp(revision, MYT)) <= day:
            return None
        opening = _timestamp(datetime.combine(day, time(11), MYT))
        closing = _timestamp(datetime.combine(day + timedelta(days=1), time(3), MYT))
        boundary = _timestamp(datetime.combine(day, time(3), MYT))
        begin = max(boundary, revision // 60 * 60)
        if not opening <= until <= closing:
            return None
        routes = db.execute("SELECT code FROM routes WHERE target=? LIMIT 2", (chat,)).fetchall()
        if len(routes) != 1:
            return None
        code = routes[0]["code"]
        key = (code, day.isoformat())
        last = db.execute(
            "SELECT * FROM work_resume_updates WHERE code=? AND day=? ORDER BY starts DESC LIMIT 1", key
        ).fetchone()
        if short and not db.execute(
                "SELECT 1 FROM work_resume_updates WHERE code=? AND day=? AND chat=? AND message_id=?",
                (*key, chat, reply_mid)).fetchone():
            return None
        duplicate = db.execute(
            "SELECT 1 FROM work_resume_updates WHERE code=? AND day=? AND chat=? AND message_id=? AND posted=?",
            (*key, chat, mid, posted)).fetchone() if adopt_manual else None
        if adopt_manual and duplicate:
            # The worker may already have processed this source, then its correction.
            db.execute("DELETE FROM staff_pauses WHERE code=? AND starts=? AND ends=?", (code, begin, until))
        if last:
            previous = (last["posted"], last["message_id"], last["revision"])
            if (posted, mid, revision) <= previous or revision < last["revision"]:
                return code if duplicate else None
            # Clip only the previous automatic pause. Independent manual pauses remain.
            cut = max(last["starts"], min(begin, until))
            db.execute("UPDATE work_resume_updates SET ends=MIN(ends,?) "
                       "WHERE code=? AND day=? AND starts=?", (cut, *key, last["starts"]))
        if report_day is not None:
            db.execute("""UPDATE room_delays SET pending=0, ends=min(ends,?), last_mid=?
                WHERE chat=? AND code=? AND day=? AND posted<=? AND mid<? AND ends>?""",
                (begin,mid,chat,code,day.isoformat(),posted,mid,begin))
        if adopt_manual:
            db.execute("DELETE FROM staff_pauses WHERE code=? AND starts=? AND ends=?", (code, begin, until))
        db.execute(
            """INSERT INTO work_resume_updates(code,day,chat,message_id,posted,revision,starts,ends,retrospective_start,day_off)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code,day,starts) DO UPDATE SET chat=excluded.chat,
               message_id=excluded.message_id,posted=excluded.posted,revision=excluded.revision,
               ends=excluded.ends,retrospective_start=excluded.retrospective_start,day_off=excluded.day_off""",
            (*key, chat, mid, posted, revision, begin, max(begin, until), until if until < begin else None,int(day_off)))
        db.execute("""UPDATE shift_clarifications SET done=1 WHERE chat=? AND code=? AND day=?
                      AND mid<=? AND done=0""", (chat,code,day.isoformat(),mid))
        self._resolve_shift_review(db, review_reference, chat, code, day.isoformat())
        return code

    def restore_shift_baseline(self, day, entries):
        """Restore a dated operator-confirmed schedule below the priority of live room reports."""
        boundary = _timestamp(datetime.combine(day, time(3), MYT))
        close = _timestamp(datetime.combine(day + timedelta(days=1), time(3), MYT))
        restored = 0
        with self._write() as db:
            for code, value in entries.items():
                off = value == "OFF"
                clock = None if off else _resume_clock(value, day)
                if not off and clock is None:
                    raise ValueError("invalid baseline clock")
                until = close if off else _timestamp(clock)
                restored += db.execute("""
                    INSERT INTO work_resume_updates(day,code,chat,message_id,posted,revision,starts,ends,day_off)
                    SELECT ?,r.code,r.target,0,0,0,?,?,? FROM routes r WHERE r.code=?
                      AND (SELECT count(*) FROM routes same WHERE same.target=r.target)=1
                      AND NOT EXISTS (SELECT 1 FROM work_resume_updates u WHERE u.code=r.code AND u.day=?)
                      AND NOT EXISTS (SELECT 1 FROM duty_shift_ends e WHERE e.code=r.code AND e.day=?)
                    """, (day.isoformat(),boundary,until,off,code,day.isoformat(),day.isoformat())).rowcount
        return restored

    def record_overnight_only(self, chat, mid, posted):
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        with self._write() as db:
            routes = db.execute("SELECT code FROM routes WHERE target=? LIMIT 2", (chat,)).fetchall()
            if len(routes) != 1:
                return None
            code = routes[0]["code"]
            db.execute(
                """INSERT INTO duty_ovn_only(day,code,posted,chat,message_id) VALUES(?,?,?,?,?)
                   ON CONFLICT(day,code) DO UPDATE SET posted=excluded.posted,chat=excluded.chat,
                   message_id=excluded.message_id WHERE excluded.posted<duty_ovn_only.posted""",
                (day, code, posted, chat, mid))
            return code

    def end_work_shift(self, chat_id, source_timestamp, code=None, *, review_reference=None) -> str | None:
        """End the bound worker's duty on the business day of the original post."""
        day = duty_day(datetime.fromtimestamp(source_timestamp, _LEDGER_MYT)).isoformat()
        code = _code(code) if code is not None else None
        with self._write() as db:
            routes = db.execute(
                "SELECT code FROM routes WHERE target=? AND (? IS NULL OR code=?) LIMIT 2",
                (chat_id, code, code),
            ).fetchall()
            if len(routes) != 1:
                return None
            bound_code = routes[0]["code"]
            db.execute(
                "INSERT INTO duty_shift_ends(day,code,ended_at) VALUES (?,?,?) "
                "ON CONFLICT(day,code) DO UPDATE SET ended_at=excluded.ended_at "
                "WHERE excluded.ended_at<duty_shift_ends.ended_at",
                (day, bound_code, source_timestamp),
            )
            db.execute(
                """UPDATE work_extensions SET status='cancelled'
                   WHERE day=? AND chat=? AND code=? AND status='pending' AND posted<=?""",
                (day, chat_id, bound_code, source_timestamp),
            )
            self._resolve_shift_review(db, review_reference, chat_id, bound_code, day)
            return bound_code

    def set_default(self, minutes, code=None):
        key = "" if code is None else _code(code)
        with self._write() as db:
            db.execute(
                "INSERT INTO durations VALUES (?, ?) "
                "ON CONFLICT(code) DO UPDATE SET minutes=excluded.minutes",
                (key, _duration(minutes)),
            )

    def get_default(self, code):
        key = _code(code)
        with self._lock:
            row = self._db.execute(
                "SELECT minutes FROM durations WHERE code IN (?, '') "
                "ORDER BY (code=?) DESC LIMIT 1", (key, key)
            ).fetchone()
            return (row["minutes"] or None) if row else None

    def get(self, booking_id):
        with self._lock:
            return _booking(self._db.execute(
                "SELECT * FROM bookings WHERE id=?", (booking_id,)
            ).fetchone())

    def lookup(self, source_chat, source_message):
        with self._lock:
            return _booking(self._db.execute(
                "SELECT * FROM bookings WHERE source_chat=? AND source_message=?",
                (source_chat, source_message),
            ).fetchone())

    def _track_early_booking(self, db, bid, posted, topic=0):
        if posted is None:
            return
        row = db.execute(f"""SELECT b.*, w.starts AS roster_start FROM bookings b
                LEFT JOIN duty_windows w ON w.code=b.code AND w.day=date(b.starts,'unixepoch','+5 hours')
                WHERE b.id=? AND b.state IN {OCCUPIED} AND NOT {IS_OVERNIGHT_BOOKING}""", (bid,)).fetchone()
        if not row or posted >= row["starts"] + CHECKIN_GRACE_SECONDS:
            return
        start = datetime.fromtimestamp(row["starts"], MYT)
        day = duty_day(start).isoformat()
        report = db.execute("""SELECT revision,ends,day_off FROM work_resume_updates
                WHERE code=? AND day=? ORDER BY revision DESC,message_id DESC LIMIT 1""",
                (row["code"],day)).fetchone()
        opening = report["ends"] if report else row["roster_start"]
        if (opening is None or opening <= row["starts"] or report and report["day_off"]
                or not report and db.execute("""SELECT 1 FROM room_shift_starts
                    WHERE day=? AND code=? AND opens<=?""",(day,row["code"],row["starts"])).fetchone()):
            return
        local = row["source_chat"] == row["target_chat"]
        db.execute("""INSERT OR IGNORE INTO early_bookings
                (booking_id,day,code,chat,mid,topic,posted,scheduled,expires,question)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (bid,day,row["code"],row["target_chat"],
                row["source_message"] if local else -bid, (topic or 0) if local else 0,
                posted,row["starts"],row["starts"]+CHECKIN_GRACE_SECONDS,
                _early_question(row["code"], start)))

    @staticmethod
    def _open_early_shift(db, bid, opens):
        early = db.execute("SELECT * FROM early_bookings WHERE booking_id=?", (bid,)).fetchone()
        if not early:
            return
        db.execute("""INSERT INTO early_shift_openings VALUES(?,?,?,?)
                ON CONFLICT(booking_id) DO UPDATE SET opens=min(opens,excluded.opens)""",
                (bid,early["day"],early["code"],opens))
        # Clip the original opening notice only. A new room report, independent
        # break, day off or other appointment has its own lifetime.
        db.execute("""UPDATE work_resume_updates SET ends=max(starts,?)
                WHERE day=? AND code=? AND revision<=? AND day_off=0 AND ends>?""",
                (opens,early["day"],early["code"],early["posted"],opens))

    def restore_early_bookings(self, now):
        """Recover still-live ordinary orders on upgrade using their recorded message time."""
        stamp = _timestamp(now)
        with self._write() as db:
            rows = db.execute(f"""SELECT b.id,i.revision,i.topic FROM bookings b
                    JOIN booking_intake i ON i.chat=b.source_chat AND i.mid=b.source_message
                    JOIN routes r ON r.code=b.code AND r.target=b.target_chat
                    WHERE b.state='sent' AND b.starts BETWEEN ? AND ?
                    AND NOT {IS_OVERNIGHT_BOOKING}
                    AND NOT EXISTS(SELECT 1 FROM early_bookings q WHERE q.booking_id=b.id)
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                    AND NOT EXISTS(SELECT 1 FROM booking_attendance a WHERE a.booking_id=b.id)""",
                    (stamp-CHECKIN_GRACE_SECONDS,stamp+86400)).fetchall()
            for row in rows:
                self._track_early_booking(db,row["id"],row["revision"],row["topic"])

    def scheduled_arrival(self, message):
        """Attach an arrival to the quoted booking. Message IDs belong to their own chat and topic."""
        target = message.get("reply_to_message") or {}
        chat, mid, posted = message["chat"]["id"], message["message_id"], message.get("date")
        ref, topic = target.get("message_id"), source_topic(message)
        if (not posted or not isinstance(ref,int) or not 0 < ref < mid or target.get("chat",{}).get("id") != chat
                or source_topic(target) != topic or not _sp_original(message) or not _room_arrival_cue(message)):
            return False
        with self._write() as db:
            source = self.is_ovn_source(chat, topic)
            if source:
                rows = db.execute("""SELECT b.* FROM bookings b WHERE (b.source_chat=? AND b.source_message=?)
                    OR b.id IN (SELECT booking_id FROM work_ovn_receipts WHERE chat=? AND message_id=?)""",
                    (chat,ref,chat,ref)).fetchall()
                if not rows and _sp_original(target):
                    # Passive SP topics do not create a booking. Match the exact native room copy.
                    body = (target.get("text") or target.get("caption") or "").strip()
                    order = _menu_booking(body,target.get("date")) or _quoted_work_order(message,target)
                    if order and not order.overnight:
                        rows = db.execute("""SELECT DISTINCT b.* FROM booking_intake i
                            JOIN work_ovn_receipts r ON r.chat=i.chat AND r.message_id=i.mid
                            JOIN bookings b ON b.id=r.booking_id WHERE i.source='room' AND i.body=?
                            AND b.target_chat=i.chat AND b.code=? AND b.starts=?""",
                            (body,order.code,_timestamp(order.start))).fetchall()
            else:
                rows = self._work_reply_candidates(db,chat,ref,include_retimes=True)
            if len(rows)!=1:
                return False
            row = rows[0]
            bid, room = row["id"], row["target_chat"]
            if self.get_route(row["code"])!=room or (not source and room!=chat):
                return False
            if row["state"]!="sent":
                return False
            if db.execute(f"""SELECT 1 FROM bookings b WHERE b.id=? AND ({IS_OVERNIGHT_BOOKING}
                    OR EXISTS(SELECT 1 FROM ordinary_visits WHERE booking_id=b.id)
                    OR EXISTS(SELECT 1 FROM booking_attendance WHERE booking_id=b.id)
                    OR EXISTS(SELECT 1 FROM work_outcalls WHERE booking_id=b.id))""",(bid,)).fetchone():
                return False
            if not row["starts"]-3600 <= posted <= row["starts"]+CHECKIN_GRACE_SECONDS:
                return False
            if source:
                anchor = db.execute("""SELECT r.message_id,i.topic FROM work_ovn_receipts r
                    JOIN booking_intake i ON i.chat=r.chat AND i.mid=r.message_id
                    WHERE r.chat=? AND r.booking_id=? AND i.source='room' ORDER BY i.posted LIMIT 1""",
                    (room,bid)).fetchone()
                local_mid, local_topic = (anchor[0],anchor[1]) if anchor else (-bid,0)
            else:
                local_mid, local_topic = mid, topic or 0
            db.execute("""INSERT INTO booking_waits(booking_id,chat,topic,mid,posted,follow_up,arrived)
                VALUES(?,?,?,?,?,?,1) ON CONFLICT(booking_id) DO UPDATE SET arrived=1""",
                (bid,room,local_topic,local_mid,posted,row["starts"]+CHECKIN_GRACE_SECONDS))
            return True

    def room_wait_update(self, message, text):
        cancel = _WAIT_CANCEL.fullmatch(text)
        if not (cancel or _ROOM_WAIT.fullmatch(text)) or not _direct_worker_author(message) or not message.get("date"):
            return False
        chat, mid = message["chat"]["id"], message["message_id"]
        posted = message.get("edit_date") or message["date"]
        topic = source_topic(message) or 0
        reply = message.get("reply_to_message") or {}
        ref = reply.get("message_id")
        if reply and (reply.get("chat",{}).get("id")!=chat or (source_topic(reply) or 0)!=topic
                      or not isinstance(ref,int) or not 0<ref<mid):
            return False
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes)!=1 or self.is_roster_feed(chat) or self.is_ovn_source(chat,source_topic(message)):
                return False
            rows = db.execute(f"""SELECT b.id,w.posted AS last_wait,w.mid AS last_mid FROM bookings b
                LEFT JOIN booking_waits w ON w.booking_id=b.id
                LEFT JOIN early_bookings q ON q.booking_id=b.id
                LEFT JOIN booking_intake i ON i.chat=b.source_chat AND i.mid=b.source_message
                WHERE b.target_chat=:chat AND b.code=:code AND b.state='sent' AND NOT {IS_OVERNIGHT_BOOKING}
                AND (b.source_chat!=:chat OR b.source_message<:mid OR (:editing AND b.source_message=:mid))
                AND coalesce(w.topic,q.topic,CASE WHEN b.source_chat=:chat THEN i.topic END,0)=:topic
                AND (:cancel=0 OR w.booking_id IS NOT NULL)
                AND (w.booking_id IS NOT NULL OR (b.starts+:grace>=:posted AND
                    (b.starts<=:posted OR :ref IS NOT NULL OR q.prompt=:mid-1)))
                AND (w.answer_by IS NULL OR :posted<=w.answer_by)
                AND (:ref IS NULL OR :ref IN (w.mid,w.prompt_mid,q.prompt,q.mid,b.target_message)
                    OR EXISTS (SELECT 1 FROM work_ovn_receipts r WHERE r.booking_id=b.id AND r.chat=:chat AND r.message_id=:ref)
                    OR EXISTS (SELECT 1 FROM work_retime_events r WHERE r.booking_id=b.id AND r.chat=:chat
                               AND r.message_id=:ref AND r.applied=1))
                AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                AND NOT EXISTS(SELECT 1 FROM booking_attendance a WHERE a.booking_id=b.id)
                AND NOT EXISTS(SELECT 1 FROM work_outcalls o WHERE o.booking_id=b.id)
                AND NOT EXISTS(SELECT 1 FROM work_extensions e WHERE e.chat=b.source_chat
                               AND e.message_id=b.source_message AND e.status='started')
                LIMIT 2""",dict(chat=chat,mid=mid,topic=topic,posted=posted,code=codes[0],ref=ref,
                                cancel=int(bool(cancel)),editing=int(bool(message.get("edit_date"))),grace=CHECKIN_GRACE_SECONDS)).fetchall()
            if len(rows)!=1:
                return False
            row = rows[0]
            if row["last_wait"] is not None and (posted,mid)<=(row["last_wait"],row["last_mid"]):
                return True
            bid = row["id"]
            if cancel:
                self._open_early_shift(db,bid,(posted//60)*60)
                db.execute("UPDATE bookings SET state='cancelled' WHERE id=?", (bid,))
                db.execute("INSERT OR IGNORE INTO room_rebook_events VALUES(?,?,'cancel',NULL)",(bid,mid))
            else:
                db.execute("""INSERT INTO booking_waits(booking_id,chat,topic,mid,posted,follow_up)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(booking_id) DO UPDATE SET mid=excluded.mid,
                    posted=excluded.posted,follow_up=excluded.follow_up,prompt_mid=NULL,answer_by=NULL,retry_at=0""",
                    (bid,chat,topic,mid,posted,posted+CHECKIN_GRACE_SECONDS))
                db.execute("UPDATE early_bookings SET status='waiting' WHERE booking_id=?", (bid,))
            return True

    def answer_early_booking(self, message, text):
        if not _direct_worker_author(message) or not message.get("date"):
            return False
        yes = _CONTEXT_YES.fullmatch(text) or re.fullmatch(r"(?:这单|這單)?(?:可以(?:提早)?接?|能接|boleh|can)",text,_FLAGS)
        no = _CONTEXT_NO.fullmatch(text) or re.fullmatch(r"(?:这单|這單)?(?:不可以|不能接|接不了|tak boleh|cannot)",text,_FLAGS)
        if not (yes or no):
            return False
        reply = message.get("reply_to_message") or {}
        chat, posted = message["chat"]["id"], message["date"]
        ref = reply.get("message_id")
        if reply and (reply.get("chat",{}).get("id") != chat or source_topic(reply)!=source_topic(message)):
            return False
        with self._write() as db:
            rows = db.execute("""SELECT q.* FROM early_bookings q JOIN bookings b ON b.id=q.booking_id
                    JOIN routes r ON r.code=b.code AND r.target=q.chat
                    WHERE q.chat=? AND q.topic=? AND q.status IN ('pending','accepted')
                    AND b.state='sent' AND q.scheduled=b.starts AND q.posted<=? AND q.expires>?
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                    AND ((? IS NOT NULL AND ? IN (q.mid,q.prompt)) OR
                         (? IS NULL AND q.prompt=?)) LIMIT 2""",
                    (chat,source_topic(message) or 0,posted,posted,ref,ref,ref,message["message_id"]-1)).fetchall()
            if len(rows)!=1:
                return False
            row = rows[0]
            if no:
                db.execute("UPDATE bookings SET state='cancelled' WHERE id=?", (row["booking_id"],))
            db.execute("UPDATE early_bookings SET status=? WHERE booking_id=?",
                       ("refused" if no else "accepted",row["booking_id"]))
            return True

    def reserve(self, source_chat, source_message, code, start, minutes, amount, *, topic=None,
                overnight=False, origin="", work_confirmed=False, record_only=False, room_priority=False, recover=False, posted=None):
        key = _code(code)
        begin = _timestamp(start)
        with self._write() as db:
            target = self.get_route(key)
            if work_confirmed:
                if source_chat != target or overnight:
                    return Result("wrong_group")
            elif not self.is_source(source_chat, topic):
                return Result("not_source")
            previous = self.lookup(source_chat, source_message)
            if previous:
                return Result("duplicate", previous)
            event = (source_chat, source_message)
            # This deployed receipt table also links ordinary worker confirmations and SP mirrors.
            if recover and room_priority and work_confirmed:
                # Never replay an original over a subsequent cancellation, edit, or new room order.
                if db.execute("""SELECT 1 FROM booking_intake WHERE chat=? AND mid=? AND revision!=posted
                        UNION ALL SELECT 1 FROM booking_intake WHERE chat=? AND mid>?
                        UNION ALL SELECT 1 FROM work_cancel_events WHERE chat=? AND message_id>?
                        UNION ALL SELECT 1 FROM work_retime_events WHERE chat=? AND message_id>?
                        UNION ALL SELECT 1 FROM work_order_reviews WHERE chat=? AND message_id=? AND closed=1
                        LIMIT 1""", event*5).fetchone():
                    return Result("superseded")
                db.execute("DELETE FROM work_ovn_receipts WHERE chat=? AND message_id=? AND booking_id IS NULL",event)
            if db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", event).fetchone():
                return Result("observed")
            if target is None:
                return Result("no_route")
            if minutes is None:
                minutes = 60 if work_confirmed else self.get_default(key)
            duration = _duration(minutes)
            if not duration:
                return Result("need_duration")
            finish = _timestamp(start + timedelta(minutes=duration))
            occupied = db.execute(
                f"SELECT * FROM bookings WHERE code=? AND {OVERLAPS_BOOKING} "
                "ORDER BY (starts=? AND ends=?) DESC, starts, id",
                (key, finish, begin, begin, finish),
            ).fetchall()
            if occupied:
                existing = _booking(occupied[0])
                worker_origin = existing.source_chat == existing.target_chat == target
                if not overnight and not worker_origin:
                    worker_origin = db.execute(
                        "SELECT 1 FROM work_ovn_receipts WHERE chat=? AND booking_id=? LIMIT 1",
                        (target, existing.id),
                    ).fetchone() is not None
                room_price_wins = room_priority and work_confirmed and not worker_origin
                if work_confirmed or (worker_origin and not overnight):
                    matches = ((len(occupied) == 1 or room_priority) and (occupied[0]["starts"], occupied[0]["ends"]) == (begin, finish)
                               and (room_price_wins or not existing.amount or amount == "" or Decimal(existing.amount) == Decimal(str(amount)))
                               and not db.execute("SELECT 1 FROM pending_ovn_pair_members WHERE booking_id=?",
                                                  (existing.id,)).fetchone()
                               and not db.execute("SELECT 1 FROM ovn_booking_tags WHERE booking_id=? UNION ALL "
                                                  "SELECT 1 FROM ovn_order_members WHERE booking_id=?",
                                                  (existing.id, existing.id)).fetchone())
                    if matches:
                        db.execute("INSERT INTO work_ovn_receipts(chat,message_id,booking_id) VALUES(?,?,?)",
                                   (*event, existing.id))
                        if amount and (room_price_wins or not existing.amount):
                            db.execute("UPDATE bookings SET amount=? WHERE id=?", (str(amount), existing.id))
                        if work_confirmed and existing.state != "sent":
                            db.execute("UPDATE bookings SET state='sent',target_message=? WHERE id=?",
                                       (source_message, existing.id))
                        return Result("matched", self.get(existing.id))
                # Native originals and registered desk orders are held while the room decides.
                if not (room_priority or record_only or (work_confirmed and posted is None)):
                    if work_confirmed or (worker_origin and not overnight):
                        db.execute("INSERT INTO work_ovn_receipts(chat,message_id,booking_id) VALUES(?,?,NULL)", event)
                    return Result("conflict", existing)
            if posted is not None and not work_confirmed:
                waiting = db.execute("""SELECT b.* FROM booking_waits w JOIN bookings b ON b.id=w.booking_id
                    WHERE b.code=? AND b.state='sent' AND b.starts<? AND ?<=max(w.follow_up,?) LIMIT 1""",
                    (key,finish,begin,posted)).fetchone()
                if waiting:
                    return Result("conflict", _booking(waiting))
            if not work_confirmed and db.execute(
                    "SELECT 1 FROM outcall_travel WHERE code=? AND starts<? AND ends>? LIMIT 1",
                    (key,finish,begin)).fetchone():
                return Result("travelling")
            inserted = db.execute(
                "INSERT INTO bookings "
                "(source_chat,source_message,code,starts,ends,amount,target_chat,state,target_message) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (*event, key, begin, finish, str(amount), target,
                 "sent" if work_confirmed or record_only else "held", source_message if work_confirmed else None),
            )
            if work_confirmed:
                db.execute("INSERT INTO work_ovn_receipts(chat,message_id,booking_id) VALUES(?,?,?)",
                           (*event, inserted.lastrowid))
            if overnight:
                db.execute("INSERT INTO ovn_booking_tags (booking_id,duty_day,origin) VALUES (?,?,?)",
                           (inserted.lastrowid, duty_day(start).isoformat(), origin))
            if not overnight:
                self._track_early_booking(db,inserted.lastrowid,posted,topic)
            return Result("new", self.get(inserted.lastrowid))

    def queue_outcall(self, chat, mid, topic, posted, code, minutes, base, fee, *, send_now=False, service=None):
        day = duty_day(datetime.fromtimestamp(posted, MYT))
        close = _timestamp(datetime.combine(day + timedelta(days=1), time(3), MYT))
        departed = posted // 60 * 60 if send_now else None
        if send_now:
            # Travel already occupies the room's worker. Even immediate arrival
            # could not complete the announced service before this lower bound.
            close = max(close, departed + minutes * 60)
        with self._write() as db:
            if self.get_route(code) != chat or not 1 <= minutes <= 1440:
                return False
            if send_now and self.work_codes(chat) != [_code(code)]:
                return False
            inserted = db.execute(
                """INSERT OR IGNORE INTO work_outcalls
                   (chat,original,topic,posted,closing,code,minutes,base,fee,departed,departure_mid,service)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (chat,mid,topic,posted,close,_code(code),minutes,base,fee,departed,mid if send_now else None,service))
            if inserted.rowcount:
                db.execute("INSERT INTO work_outcall_events VALUES(?,?,?)", (chat,mid,mid))
            elif send_now:
                # Older workers may already have queued this exact native post
                # with a 3am travel cutoff. Never revise a different or closed job.
                db.execute(
                    """UPDATE work_outcalls SET departed=coalesce(departed,?),
                       departure_mid=coalesce(departure_mid,?),
                       closing=max(closing,coalesce(departed,?)+minutes*60)
                       WHERE chat=? AND original=? AND topic=? AND posted=? AND code=?
                       AND minutes=? AND base=? AND fee=? AND cancelled=0 AND booking_id IS NULL""",
                    (departed,mid,departed,chat,mid,topic,posted,_code(code),minutes,base,fee))
            return True

    def outcall_event(self, chat, mid, topic, posted, event, *, reply_mid=None, lobby=None, sender=None, job=None):
        """Match a human update to one native order in the same routed chat and topic."""
        with self._write() as db:
            if db.execute("SELECT 1 FROM work_outcall_events WHERE chat=? AND mid=?", (chat,mid)).fetchone():
                return Result("duplicate")
            if event == "in" and db.execute(
                    "SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", (chat,mid)).fetchone():
                return Result("duplicate")
            anchor = db.execute("SELECT original FROM work_outcall_events WHERE chat=? AND mid=?",
                                (chat,reply_mid)).fetchone() if reply_mid else None
            if reply_mid is not None and anchor is None:
                return Result("unmatched")
            candidates = db.execute(
                """SELECT o.* FROM work_outcalls o JOIN routes r ON r.code=o.code AND r.target=o.chat
                   WHERE o.chat=? AND o.topic=? AND o.original<? AND o.posted<=?
                   AND (o.closing>? OR (?='in' AND o.departed IS NOT NULL AND o.closing+8*3600>?))
                   AND o.cancelled=0 AND o.booking_id IS NULL AND (? IS NULL OR o.original=?)
                   AND (?='depart' OR (o.departure_mid<? AND o.departed<=?))
                   ORDER BY o.original LIMIT 2""",
                (chat,topic,mid,posted,posted,event,posted,
                 anchor[0] if anchor else None,anchor[0] if anchor else None,event,mid,posted),
            ).fetchall()
            if len(candidates) != 1:
                return Result("ambiguous" if candidates else "unmatched")
            order = candidates[0]
            key = (chat, order["original"])
            if event == "depart":
                if order["departed"] is not None:
                    return Result("duplicate")
                db.execute("UPDATE work_outcalls SET departed=?,departure_mid=? WHERE chat=? AND original=?",
                           (posted//60*60, mid, *key))
            elif event == "lobby":
                if order["departed"] is None or not order["departed"] <= lobby < order["closing"]:
                    return Result("unmatched")
                db.execute("UPDATE work_outcalls SET lobby=? WHERE chat=? AND original=?", (lobby,*key))
            elif event == "in":
                if order["departed"] is None:
                    return Result("unmatched")
                if not anchor and db.execute(
                        """SELECT 1 FROM work_extensions WHERE chat=? AND topic=? AND day=?
                           AND status='pending' AND message_id<? AND posted<=?""",
                        (chat,topic,duty_day(datetime.fromtimestamp(posted, MYT)).isoformat(),mid,posted)).fetchone():
                    return Result("ambiguous")
            else:
                raise ValueError("未知的外出订单状态")
            db.execute("INSERT INTO work_outcall_events VALUES(?,?,?)", (chat,mid,order["original"]))
            if event == "in":
                result = self._book_outcall(db, order, mid, posted//60*60)
                if sender and result.booking:
                    self._remember_started_visit(db, result.booking, chat, mid, topic, posted, sender, job)
                return result
            return Result(event)

    def _book_outcall(self, db, order, mid, start):
        chat, code, original = order["chat"], order["code"], order["original"]
        end = start + order["minutes"] * 60
        total = order["base"] + order["fee"]
        overlaps = db.execute(
            f"""SELECT b.*, {IS_OVERNIGHT_BOOKING} AS overnight FROM bookings b WHERE code=?
                AND state IN {OCCUPIED} AND ends>?
                AND (starts<? OR (starts<? AND {IS_OVERNIGHT_BOOKING})) ORDER BY starts,id""",
            (code, order["departed"] or start, end, end+OVERNIGHT_LEAD_SECONDS)).fetchall()
        # The same confirmed ordinary job can already exist at the desk or in the work chat.
        # Reuse one corroborated booking; never attach an unrelated reservation just for overlapping.
        mirrors = [b for b in overlaps if not b["overnight"] and b["target_chat"]==chat
                   and b["starts"]==start and b["ends"]==end and b["amount"]
                   and Decimal(b["amount"])==total]
        prior_anchor = db.execute("SELECT id FROM bookings WHERE source_chat=? AND source_message=?",
                                  (chat,original)).fetchone()
        if prior_anchor and (len(mirrors) != 1 or prior_anchor[0] != mirrors[0]["id"]):
            return Result("source_conflict")
        if len(mirrors) == 1:
            bid = mirrors[0]["id"]
            conflict = len(overlaps) > 1
            # A native confirmation settles local occupancy without resending to the worker.
            if mirrors[0]["state"] != "sent":
                db.execute("UPDATE bookings SET state='sent',target_message=? WHERE id=?", (mid,bid))
        else:
            conflict = bool(overlaps)
            inserted = db.execute(
                """INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,target_chat,target_message,state)
                   VALUES(?,?,?,?,?,?,?,?,'sent')""",
                (chat,original,code,start,end,str(total),chat,mid))
            bid = inserted.lastrowid
        db.execute("UPDATE work_outcalls SET booking_id=? WHERE chat=? AND original=?", (bid,chat,original))
        if order["service"] and _crosses_duty_close(datetime.fromtimestamp(order["posted"], MYT), order["minutes"] // 60):
            key = f"work:{chat}:{original}"
            work = WorkOvernight(code, "未注明", datetime.fromtimestamp(start, MYT), order["minutes"],
                                 order["service"], order["base"], order["fee"])
            day = duty_day(datetime.fromtimestamp(order["posted"], MYT)).isoformat()
            db.execute("INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?)",
                       (key, day, work.agent, "worker group", work.service, work.base, work.supplement, total))
            db.execute("INSERT INTO ovn_order_members VALUES(?,?)", (bid, key))
            self._remember_work_original(db, key, work)
        db.execute("""INSERT INTO work_ovn_receipts(chat,message_id,booking_id)
                      SELECT chat,mid,? FROM work_outcall_events WHERE chat=? AND original=?
                      ON CONFLICT(chat,message_id) DO NOTHING""",
                   (bid,chat,original))
        return Result("conflict" if conflict else "booked", self.get(bid))

    def queue_extension(self, chat, mid, topic, posted, minutes, amount):
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        with self._write() as db:
            codes = db.execute("SELECT code FROM routes WHERE target=? LIMIT 2", (chat,)).fetchall()
            if len(codes) != 1:
                return "ambiguous" if codes else "unbound"
            inserted = db.execute(
                """INSERT OR IGNORE INTO work_extensions(chat,message_id,topic,code,day,posted,minutes,amount,status)
                   VALUES(?,?,?,?,?,?,?,?,'pending')""",
                (chat, mid, topic, codes[0]["code"], day, posted, minutes, amount),
            )
            return "queued" if inserted.rowcount else "duplicate"

    def mirror_waiting_codes(self, at_datetime):
        stamp = _timestamp(at_datetime)
        with self._lock:
            return {r[0] for r in self._db.execute("""SELECT DISTINCT code FROM mirror_wait_intervals
                    WHERE day=? AND starts<=? AND ends>?""", (duty_day(at_datetime).isoformat(),stamp,stamp))}

    def note_unbooked_room_arrival(self, message, cue):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        named_code, amount = cue
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat", {}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        with self._write() as db:
            codes = self.work_codes(chat)
            if (len(codes) != 1 or (named_code and named_code != codes[0])
                    or self.is_roster_feed(chat) or self.is_ovn_source(chat, source_topic(message))):
                return False
            code = codes[0]
            if self.mirror_copy(chat, mid, topic):
                return True
            if reply and (_menu_booking(reply.get("text") or reply.get("caption") or "",reply.get("date"))
                          or self._work_reply_candidates(db,chat,reply.get("message_id"),include_retimes=True)):
                return False
            if db.execute(f"""SELECT 1 FROM bookings WHERE code=:code AND state IN {OCCUPIED}
                    AND starts<=:soon AND ends>:now
                    UNION ALL SELECT 1 FROM availability_blocks WHERE code=:code AND starts<=:now AND ends>:now
                    UNION ALL SELECT 1 FROM room_requests WHERE chat=:chat AND topic=:topic AND code=:code
                        AND closed=0 AND posted BETWEEN :oldest AND :now LIMIT 1""",
                    dict(code=code,chat=chat,topic=topic,now=posted,soon=posted+CHECKIN_GRACE_SECONDS,
                         oldest=posted-3600)).fetchone():
                return False
            candidates = db.execute("""SELECT * FROM mirror_candidate_status WHERE chat=? AND code=? AND topic=?
                    AND posted<=? AND deadline>? AND closed IS NULL AND peer_checkin IS NULL LIMIT 2""",
                    (chat,code,topic,posted,posted)).fetchall()
            if candidates:
                if len(candidates) == 1:
                    offer = candidates[0]
                    if offer["arrival_activity"] is not None and offer["mid"] < mid:
                        db.execute("""INSERT OR IGNORE INTO mirror_copies VALUES(?,?,?)""",(chat,mid,offer["mid"]))
                        db.execute("""UPDATE mirror_offers SET arrival_activity=max(arrival_activity,?),
                            amount=CASE WHEN amount='' THEN ? ELSE amount END WHERE chat=? AND mid=?""",
                            (posted,amount,chat,offer["mid"]))
                        db.execute("""UPDATE mirror_short_context SET last_mid=max(last_mid,?)
                            WHERE chat=? AND topic=? AND original=?""",(mid,chat,topic,offer["mid"]))
                return True
            added = self._register_mirror_offer(db,message,(None,60,amount,f"room-arrival:{chat}:{mid}",True))
            if added:
                db.execute("UPDATE mirror_offers SET arrival_ref=? WHERE chat=? AND mid=?",
                           (reply.get("message_id", 0), chat, mid))
            return added

    def reconcile_room_arrivals(self, now):
        """Associate a provisional arrival with a subsequently recovered native order."""
        stamp = _timestamp(now)
        with self._write() as db:
            arrivals = db.execute("""SELECT o.* FROM mirror_offers o JOIN routes r
                ON r.target=o.chat AND r.code=o.code WHERE o.closed IS NULL AND o.booking_id IS NULL
                AND o.origin=('room-arrival:'||o.chat||':'||o.mid) AND o.forwarded=0
                AND o.posted BETWEEN ? AND ? AND o.arrival_activity=o.posted AND o.amount=''
                AND o.acknowledged IS NULL AND coalesce(o.arrival_ref,-1)!=0
                AND NOT EXISTS(SELECT 1 FROM mirror_copies c WHERE c.chat=o.chat
                               AND c.original=o.mid AND c.mid!=o.mid)""",
                (stamp-CHECKIN_GRACE_SECONDS, stamp)).fetchall()
            for arrival in arrivals:
                matches = db.execute(f"""SELECT b.*,i.body,i.posted AS order_posted FROM bookings b
                    JOIN booking_intake i ON i.chat=b.source_chat AND i.mid=b.source_message
                    WHERE b.state='sent' AND b.source_chat=b.target_chat AND b.target_chat=:chat
                    AND b.code=:code AND i.topic=:topic AND i.source='room' AND i.revision=i.posted
                    AND b.source_message<:mid AND i.posted<=:posted
                    AND b.starts BETWEEN :posted-900 AND :posted+900
                    AND NOT {IS_OVERNIGHT_BOOKING} LIMIT 2""",dict(arrival)).fetchall()
                if len(matches)!=1:
                    continue
                order = matches[0]
                if arrival["arrival_ref"] is not None and arrival["arrival_ref"] != order["source_message"]:
                    continue
                # Older provisional rows lack the reply ID. Require a unique, unchanged
                # ETA original and no intervening order or competing room signal.
                line = _relative_room_line(_work_order_lines(order["body"]), order["order_posted"])
                if not line or (arrival["arrival_ref"] is None and order["source_message"] + 1 != arrival["mid"]):
                    continue
                try:
                    original = parse_order(line, datetime.fromtimestamp(order["order_posted"], MYT))
                except OrderError:
                    continue
                if not original or original.code != order["code"] or _timestamp(original.start) != order["starts"]:
                    continue
                if db.execute("""SELECT 1 FROM booking_intake WHERE chat=? AND mid>? AND mid<?
                        UNION ALL SELECT 1 FROM ordinary_visits WHERE booking_id=?
                        UNION ALL SELECT 1 FROM booking_attendance WHERE booking_id=?
                        UNION ALL SELECT 1 FROM booking_waits WHERE booking_id=? LIMIT 1""",
                        (arrival["chat"],order["source_message"],arrival["mid"],order["id"],order["id"],order["id"])).fetchone():
                    continue
                db.execute("""INSERT INTO booking_waits(booking_id,chat,topic,mid,posted,follow_up,arrived)
                    VALUES(?,?,?,?,?,?,1)""", (order["id"],arrival["chat"],arrival["topic"],arrival["mid"],
                    arrival["posted"],order["starts"]+CHECKIN_GRACE_SECONDS))
                db.execute("""UPDATE mirror_offers SET closed=posted,close_reason='scheduled_arrival'
                    WHERE chat=? AND mid=?""", (arrival["chat"],arrival["mid"]))


    @staticmethod
    def _restore_mirror_prices(db):
        # Original short offers retain the normalized message in the stable deduplication key.
        rows = db.execute("""SELECT chat,mid,origin,booking_id FROM mirror_offers
            WHERE amount='' AND origin LIKE '%:short:%'""").fetchall()
        for chat, mid, origin, booking_id in rows:
            body = origin.partition(":short:")[2].removesuffix(f":{chat}:{mid}")
            arrival = _MIRROR_ARRIVAL.fullmatch(body)
            compact = _MIRROR_SHORT.fullmatch(body)
            price = arrival["price"] if arrival else compact[2] if compact else None
            if price:
                db.execute("UPDATE mirror_offers SET amount=? WHERE chat=? AND mid=?", (price,chat,mid))
                db.execute("UPDATE bookings SET amount=? WHERE id=? AND amount=''", (price,booking_id))

    def register_mirror_offer(self, message, offer):
        with self._write() as db:
            added = self._register_mirror_offer(db, message, offer)
            if added and offer[4] and _direct_worker_author(message):
                self._join_pending_mirror_price(db, message)
            return added

    def _join_pending_mirror_price(self, db, message):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        offer = self.mirror_copy(chat, mid, topic)
        if not offer or offer["closed"] is not None or offer["peer_checkin"] is not None:
            return
        target = message.get("reply_to_message") or {}
        if target and (target.get("chat", {}).get("id") != chat or (source_topic(target) or 0) != topic):
            return
        ref = target.get("message_id")
        candidates = db.execute("""SELECT d.mid,d.fields FROM room_dispatches d
            WHERE chat=? AND topic=? AND code=? AND closed=0 AND booking_id IS NULL AND mid<? AND expires>?
            AND ((? IS NOT NULL AND mid=?) OR (? IS NULL AND sender=? AND posted BETWEEN ? AND ?))
            ORDER BY mid DESC LIMIT 2""", (chat,topic,offer["code"],mid,posted,ref,ref,ref,
                message["from"]["id"],posted-900,posted)).fetchall()
        if len(candidates) != 1:
            return
        root, fields = candidates[0]
        fields = json.loads(fields)
        if set(fields) != {"price"} or (offer["amount"] and offer["amount"] != fields["price"]):
            return
        db.execute("UPDATE mirror_offers SET amount=? WHERE chat=? AND mid=?", (fields["price"],chat,offer["mid"]))
        db.execute("INSERT OR IGNORE INTO mirror_copies VALUES(?,?,?)",(chat,root,offer["mid"]))
        db.execute("UPDATE room_dispatches SET closed=1 WHERE chat=? AND mid=?", (chat,root))

    def replay_mirror_change(self, message, hours):
        """Reconcile an old one-hour fallback using the native worker amendment and archived room receipts."""
        if not 1 <= hours <= 24 or not _direct_worker_author(message) or message.get("edit_date"):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        codes = self.work_codes(chat)
        if len(codes)!=1 or self.is_roster_feed(chat) or self.is_ovn_source(chat, source_topic(message)):
            return False
        code, topic = codes[0], source_topic(message) or 0
        day = duty_day(datetime.fromtimestamp(posted,MYT)).isoformat()
        with self._write() as db:
            receipts = db.execute("""SELECT mid,body,posted,revision,reply_mid FROM booking_intake
                WHERE source='room' AND chat=? AND topic=? AND code=? AND day=? AND posted BETWEEN ? AND ?
                ORDER BY mid""",(chat,topic,code,day,posted-900,posted+900)).fetchall()
            roots = [r for r in receipts if r["mid"]<mid and _MIRROR_OVN.fullmatch(r["body"])]
            visits = db.execute("""SELECT v.*,b.source_chat,b.source_message,b.amount,b.starts,b.ends,b.state
                FROM ordinary_visits v JOIN bookings b ON b.id=v.booking_id
                WHERE v.chat=? AND v.topic=? AND v.code=? AND v.day=? AND v.mid>? AND v.posted BETWEEN ? AND ?""",
                (chat,topic,code,day,mid,posted,posted+900)).fetchall()
            if len(roots)!=1 or len(visits)!=1:
                return False
            root, visit = roots[0], visits[0]
            original = _MIRROR_OVN.fullmatch(root["body"])
            if (original["code"].upper()!=code or visit["sender"]!=message["from"]["id"]
                    or visit["checkout_mid"] or visit["state"]!="sent" or visit["source_chat"]!=chat
                    or visit["starts"]!=visit["posted"]//60*60 or root["revision"]!=root["posted"]):
                return False
            between = [r for r in receipts if root["mid"]<r["mid"]<=visit["mid"]]
            if any(r["revision"]!=r["posted"] for r in between):
                return False
            # Require both the newly confirmed price and the numbered check-in to agree.
            checks = [r for r in between if r["mid"]==visit["mid"]]
            signal = _numbered_checkin(checks[0]["body"]) if checks else None
            prices = [r["mid"] for r in between if mid<r["mid"]<visit["mid"] and r["body"]==visit["amount"]]
            if (not signal or signal["amount"]!=visit["amount"] or len(prices)!=1
                    or not root["mid"]<=visit["source_message"]<=visit["mid"]
                    or (visit["source_message"] not in (prices[0],visit["mid"],root["mid"]) and not
                        db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=? AND booking_id=?",
                                   (chat,prices[0],visit["booking_id"])).fetchone())
                    or any(r["mid"] not in (mid,prices[0],visit["mid"]) and
                        (r["body"].lower() in ("cc","cancel","out","no see") or _MIRROR_CHANGE.fullmatch(r["body"])
                         or _MIRROR_OVN.fullmatch(r["body"])) for r in between)):
                return False
            bid = visit["booking_id"]
            linked = db.execute("SELECT booking_id FROM work_ovn_receipts WHERE chat=? AND message_id=?",
                                (chat,root["mid"])).fetchone()
            if linked and linked[0]!=bid:
                return False
            if db.execute(f"SELECT 1 FROM bookings b WHERE b.id=? AND {IS_OVERNIGHT_BOOKING}",(bid,)).fetchone():
                return bool(linked and visit["ends"]==visit["starts"]+hours*3600)
            if visit["ends"]!=visit["starts"]+3600:
                return False
            for receipt in (mid,prices[0],visit["mid"]):
                conflict = db.execute("SELECT booking_id FROM work_ovn_receipts WHERE chat=? AND message_id=?",
                                      (chat,receipt)).fetchone()
                if conflict and conflict[0]!=bid:
                    return False
            db.execute("UPDATE bookings SET ends=? WHERE id=?",(visit["starts"]+hours*3600,bid))
            db.execute("INSERT INTO ovn_booking_tags VALUES(?,?,?)",(bid,day,"Mirror OVN"))
            for receipt in (root["mid"],mid,prices[0],visit["mid"]):
                db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)",(chat,receipt,bid))
            return True

    def change_mirror_hours(self, message, hours):
        if not 1 <= hours <= 24 or not _direct_worker_author(message):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat",{}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        with self._write() as db:
            ref = reply.get("message_id")
            rows = db.execute("""SELECT o.mid,o.code,n.duration_mid FROM mirror_candidate_status o
                LEFT JOIN mirror_overnights n ON n.chat=o.chat AND n.original=o.mid
                WHERE o.chat=? AND o.topic=? AND o.mid<? AND o.posted<=? AND o.deadline>?
                AND o.closed IS NULL AND o.peer_checkin IS NULL AND (? IS NULL OR EXISTS
                    (SELECT 1 FROM mirror_copies c WHERE c.chat=o.chat AND c.mid=? AND c.original=o.mid))
                LIMIT 2""",(chat,topic,mid,posted,posted,ref,ref)).fetchall()
            if len(rows)!=1 or rows[0]["duration_mid"] is None or self.work_codes(chat)!=[rows[0]["code"]]:
                return False
            root = rows[0]["mid"]
            if mid >= rows[0]["duration_mid"]:
                db.execute("UPDATE mirror_offers SET minutes=? WHERE chat=? AND mid=?", (hours*60,chat,root))
                db.execute("UPDATE mirror_overnights SET duration_mid=? WHERE chat=? AND original=?", (mid,chat,root))
            db.execute("INSERT OR IGNORE INTO mirror_copies VALUES(?,?,?)",(chat,mid,root))
            return True

    def note_mirror_price(self, message, price):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat", {}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        with self._write() as db:
            if self.mirror_copy(chat,mid,topic):
                return True
            ref = reply.get("message_id")
            rows = db.execute("""SELECT o.mid,o.code FROM mirror_candidate_status o WHERE chat=? AND topic=?
                AND mid<? AND posted<=? AND closed IS NULL AND peer_checkin IS NULL AND deadline>?
                AND ((? IS NULL AND (arrival_activity IS NOT NULL OR EXISTS
                    (SELECT 1 FROM mirror_overnights n WHERE n.chat=o.chat AND n.original=o.mid))) OR EXISTS
                (SELECT 1 FROM mirror_copies c WHERE c.chat=o.chat AND c.mid=? AND c.original=o.mid))
                LIMIT 2""", (chat,topic,mid,posted,posted,ref,ref)).fetchall()
            if len(rows) != 1 or self.work_codes(chat) != [rows[0]["code"]]:
                return False
            root = rows[0]["mid"]
            db.execute("UPDATE mirror_offers SET amount=? WHERE chat=? AND mid=?", (price,chat,root))
            db.execute("INSERT INTO mirror_copies VALUES(?,?,?)", (chat,mid,root))
            db.execute("UPDATE mirror_short_context SET last_mid=max(last_mid,?) WHERE chat=? AND topic=? AND original=?",
                       (mid,chat,topic,root))
            return True

    def _register_mirror_offer(self, db, message, offer):
        codes, minutes, amount, origin, arrival = offer
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        bound = self.work_codes(chat)
        if (len(bound) != 1 or (codes is not None and bound[0] not in codes) or self.is_roster_feed(chat)
                or self.is_ovn_source(chat, source_topic(message))):
            return False
        forwarded = any(k.startswith("forward_") for k in message)
        db.execute("""INSERT INTO mirror_offers(chat,mid,code,topic,day,posted,origin,amount,minutes,forwarded,arrival_activity)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(chat,mid) DO UPDATE SET forwarded=1
                          WHERE excluded.forwarded=1 AND mirror_offers.origin=excluded.origin
                      ON CONFLICT(chat,topic,origin) DO NOTHING""",
                   (chat,mid,bound[0],topic,day,posted,origin,amount,minutes,forwarded,posted if arrival else None))
        row = db.execute("SELECT mid,booking_id FROM mirror_offers WHERE chat=? AND topic=? AND origin=?",
                         (chat,topic,origin)).fetchone()
        if row:
            if _MIRROR_OVN.fullmatch((message.get("text") or "").strip()):
                db.execute("INSERT OR IGNORE INTO mirror_overnights VALUES(?,?,?)",(chat,row["mid"],row["mid"]))
            db.execute("INSERT OR IGNORE INTO mirror_copies VALUES(?,?,?)",(chat,mid,row["mid"]))
            if (codes is None or _LOCAL_MIRROR_PRICES.fullmatch((message.get("text") or "").strip())) and mid == row["mid"]:
                db.execute("""INSERT INTO mirror_short_context VALUES(?,?,?,?)
                        ON CONFLICT(chat,topic) DO UPDATE SET original=excluded.original,last_mid=excluded.last_mid
                        WHERE excluded.original>mirror_short_context.last_mid""", (chat,topic,mid,mid))
            if row["booking_id"]:
                db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)",(chat,mid,row["booking_id"]))
        return True

    def mirror_copy(self, chat, mid, topic):
        with self._lock:
            return self._db.execute("""SELECT o.* FROM mirror_copies c JOIN mirror_candidate_status o
                         ON o.chat=c.chat AND o.mid=c.original WHERE c.chat=? AND c.mid=? AND o.topic=?""",
                         (chat,mid,topic or 0)).fetchone()

    def short_mirror_followup(self, message, text):
        """Bare CC must follow an uninterrupted local offer and its acknowledgements."""
        if message.get("reply_to_message") or not _direct_worker_author(message):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        cancel = text.casefold() in {"cc", "取消"}
        mentions = message.get("entities") or []
        addressed = any(e.get("type") in ("mention", "text_mention") and e.get("offset")==0
                        and e.get("length")==len(text.encode("utf-16-le"))//2 for e in mentions)
        if not (cancel or addressed or text.casefold() in {"ok","okay","r","ok ka","ok na"}):
            return False
        with self._write() as db:
            if cancel and db.execute("""SELECT 1 FROM mirror_offers WHERE chat=? AND topic=? AND close_mid=?
                                        AND closed=? AND closed_by=? AND close_reason='cancelled'""",
                                     (chat,topic,mid,posted,message["from"]["id"])).fetchone():
                return True
            last = db.execute("""SELECT c.last_mid,o.* FROM mirror_short_context c
                    JOIN mirror_candidate_status o ON o.chat=c.chat AND o.mid=c.original
                    JOIN routes r ON r.target=o.chat AND r.code=o.code
                    WHERE c.chat=? AND c.topic=? AND c.last_mid=? AND o.closed IS NULL
                      AND o.peer_checkin IS NULL AND o.booking_id IS NULL AND o.day=?
                      AND o.deadline>? AND o.posted<=?""", (chat,topic,mid-1,
                        duty_day(datetime.fromtimestamp(posted, MYT)).isoformat(),posted,posted)).fetchone()
            if last is None or self.work_codes(chat)!=[last["code"]]:
                return False
            if cancel:
                other = db.execute("""SELECT 1 FROM mirror_candidate_status WHERE chat=? AND topic=?
                        AND day=? AND mid<>? AND deadline>? AND closed IS NULL AND peer_checkin IS NULL LIMIT 1""",
                        (chat,topic,last["day"],last["mid"],posted)).fetchone()
                if other:
                    return False
                db.execute("""UPDATE mirror_offers SET closed=?,close_mid=?,closed_by=?,close_reason='cancelled'
                            WHERE chat=? AND mid=?""", (posted,mid,message["from"]["id"],chat,last["mid"]))
                return True
            db.execute("UPDATE mirror_short_context SET last_mid=? WHERE chat=? AND topic=?", (mid,chat,topic))
        return False

    def follow_arrival_mirror(self, message, text):
        """Apply a room update only to a single live arrival in the same topic."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic = source_topic(message) or 0
        reply = message.get("reply_to_message")
        cancel = text.casefold() in {"cc", "取消"}
        waiting = bool(_MIRROR_ARRIVAL_WAIT.fullmatch(text))
        ack = text.casefold() in {"r", "@", "ok", "okay", "ok ka", "收到", "好"}
        named = (bool(re.fullmatch(r"[@\w'-]{1,40}", text))
                 and text.casefold() in message["chat"].get("title", "").casefold())
        if not (cancel or waiting or ack or named):
            return False
        if reply and (reply.get("chat",{}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        with self._write() as db:
            rows = db.execute("""SELECT o.*, c.last_mid FROM mirror_candidate_status o
                JOIN routes r ON r.code=o.code AND r.target=o.chat
                LEFT JOIN mirror_short_context c ON c.chat=o.chat AND c.topic=o.topic AND c.original=o.mid
                WHERE o.chat=? AND o.topic=? AND o.mid<? AND o.posted<=? AND o.deadline>?
                AND o.closed IS NULL AND o.peer_checkin IS NULL
                AND (? IS NULL OR EXISTS (SELECT 1 FROM mirror_copies copy WHERE copy.chat=o.chat
                    AND copy.mid=? AND copy.original=o.mid)) LIMIT 2""",
                (chat,topic,mid,posted,posted,reply and reply.get("message_id"),reply and reply.get("message_id"))).fetchall()
            if len(rows) != 1 or (not cancel and rows[0]["arrival_activity"] is None):
                return False
            offer = rows[0]
            if cancel:
                if not reply and offer["arrival_activity"] is None and db.execute("""SELECT 1 FROM booking_intake i WHERE i.chat=? AND i.topic=?
                        AND i.mid>? AND i.mid<? AND EXISTS (SELECT 1 FROM work_ovn_receipts r
                            WHERE r.chat=i.chat AND r.message_id=i.mid AND r.booking_id IS NOT NULL)""",
                        (chat,topic,offer["mid"],mid)).fetchone():
                    return False
                db.execute("""UPDATE mirror_offers SET closed=?,close_mid=?,closed_by=?,close_reason='cancelled'
                    WHERE chat=? AND mid=?""", (posted,mid,message["from"]["id"],chat,offer["mid"]))
                return True
            if not reply and not waiting and offer["last_mid"] != mid-1:
                return False
            if not (waiting or ack or (named and _local_package_worker(message,text,offer["code"])[0])):
                return False
            db.execute("""UPDATE mirror_offers SET arrival_activity=max(arrival_activity,?)
                WHERE chat=? AND mid=?""", (posted,chat,offer["mid"]))
            db.execute("""UPDATE mirror_short_context SET last_mid=max(last_mid,?) WHERE chat=? AND topic=?
                AND original=?""", (mid,chat,topic,offer["mid"]))
            return False

    def acknowledge_mirror(self, message, text):
        if not re.fullmatch(r"(?:ok(?:ay)?(?: (?:na )?ka)?|yes(?: ka)?|收到|好的?|可以|baik|boleh|ค่ะ|ได้ค่ะ)[.!！。]*", text, re.I):
            return
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        codes = self.work_codes(chat)
        if len(codes) != 1:
            return
        code = codes[0]
        reply = message.get("reply_to_message")
        if reply and (reply.get("chat", {}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return
        ref = reply.get("message_id") if reply else None
        with self._write() as db:
            if (code, chat, sender) not in self.numeric_checkin_scopes and not db.execute(
                    """SELECT 1 FROM ordinary_visits WHERE chat=? AND code=? AND sender=? AND mid<?
                       UNION ALL SELECT 1 FROM worker_checkin_aliases WHERE chat=? AND code=? AND sender=? AND learned_mid<?
                       LIMIT 1""", (chat,code,sender,mid,chat,code,sender,mid)).fetchone():
                return
            candidates = db.execute("""SELECT o.mid FROM mirror_candidate_status o
                WHERE o.chat=? AND o.topic=? AND o.code=? AND o.mid<? AND o.posted<=? AND o.deadline>?
                  AND o.closed IS NULL AND o.peer_checkin IS NULL
                  AND (? IS NOT NULL OR NOT EXISTS (
                      SELECT 1 FROM bookings b WHERE b.source_chat=o.chat AND b.code=o.code
                      AND b.source_message>o.mid AND b.source_message<?))
                  AND (? IS NULL OR EXISTS (SELECT 1 FROM mirror_copies c WHERE c.chat=o.chat AND c.original=o.mid AND c.mid=?))
                  LIMIT 2""", (chat,topic,code,mid,posted,posted,ref,mid,ref,ref)).fetchall()
            if len(candidates) == 1:
                db.execute("UPDATE mirror_offers SET acknowledged=coalesce(acknowledged,?) WHERE chat=? AND mid=?",
                           (posted,chat,candidates[0]["mid"]))

    def record_mirror_question(self, message):
        reply = message.get("reply_to_message") or {}
        chat, mid = message["chat"]["id"], message["message_id"]
        ref = reply.get("message_id")
        if (reply.get("chat", {}).get("id") != chat or type(ref) is not int or not 0 < ref < mid
                or source_topic(reply) != source_topic(message)):
            return False
        with self._write() as db:
            offer = self.mirror_copy(chat, ref, source_topic(message))
            if not offer or message["date"] >= offer["deadline"] or offer["closed"] is not None or offer["peer_checkin"] is not None:
                return False
            db.execute("INSERT OR IGNORE INTO mirror_questions VALUES(?,?,?,?,?)",
                       (chat, mid, offer["mid"], message["date"], message["from"]["id"]))
            return True

    def record_mirror_return(self, message):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat",{}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes) != 1 or self.is_ovn_source(chat, source_topic(message)) or self.is_roster_feed(chat):
                return False
            ref = reply.get("message_id")
            rows = db.execute("""SELECT o.mid FROM mirror_candidate_status o WHERE o.chat=? AND o.topic=? AND o.day=?
                    AND o.peer_checkin IS NULL
                    AND o.code=? AND o.close_reason='declined' AND o.booking_id IS NULL AND o.closed_by=?
                    AND o.close_mid<? AND o.closed<=? AND (? IS NULL OR o.close_mid=? OR EXISTS (
                        SELECT 1 FROM mirror_copies c WHERE c.chat=o.chat AND c.original=o.mid AND c.mid=?))
                    LIMIT 2""",(chat,topic,day,codes[0],sender,mid,posted,ref,ref,ref)).fetchall()
            if len(rows) != 1:
                return False
            db.execute("INSERT OR IGNORE INTO mirror_return_signals VALUES(?,?,?,?,?)",
                       (chat,rows[0]["mid"],mid,posted,sender))
            return True

    def mirror_response(self, message, *, decline=False, cancel=False, amount=None, job=None, payment_reply=False, short_no=False):
        """Apply a single local response, or leave the selection to a verified original reply."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        stamp = posted // 60 * 60
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat", {}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return "unmatched"
        reference = reply.get("message_id")
        payment_reply = (payment_reply and bool(amount) and type(reference) is int and reference < mid
                         and type(reply.get("date")) is int and 0 < reply["date"] <= posted)
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes) != 1 or self.is_roster_feed(chat) or self.is_ovn_source(chat, source_topic(message)):
                return "unmatched"
            code = codes[0]
            if db.execute("SELECT 1 FROM mirror_offers WHERE chat=? AND close_mid=?", (chat,mid)).fetchone():
                # Old deployments did not distinguish No see from CC. Only the exact
                # original closing event can establish the missing provenance on replay.
                if decline or cancel:
                    kind = "declined" if decline else "cancelled"
                    db.execute("""UPDATE mirror_offers SET close_reason=?,closed_by=?
                             WHERE chat=? AND code=? AND topic=? AND close_mid=? AND closed=?
                               AND booking_id IS NULL AND (close_reason IS NULL OR (close_reason=? AND closed_by IS NULL))""",
                               (kind,sender,chat,code,topic,mid,posted,kind))
                return "observed"
            if db.execute("SELECT 1 FROM work_order_reviews WHERE chat=? AND message_id=?", (chat,mid)).fetchone():
                return "observed"
            anchored = self.mirror_copy(chat, reference, topic) if reply else None
            if short_no:
                # Telegram strips nested replies. Persist the original referenced by
                # the question. An unthreaded No must immediately follow that question.
                prompt = db.execute("""SELECT original FROM mirror_questions WHERE chat=? AND mid=?
                        AND mid<? AND sender<>? AND posted BETWEEN ? AND ?""",
                        (chat,reference if reply else mid-1,mid,sender,posted-600,posted)).fetchone()
                if not prompt:
                    return "unmatched"
                anchored = self.mirror_copy(chat,prompt[0],topic)
                if not anchored:
                    return "unmatched"
            if cancel and not anchored and reply and type(reference) is int and 0 < reference < mid:
                # CC can quote an offer posted before this version was installed.
                original = _mirror_offer(reply, (reply.get("text") or "").strip())
                if (original and reply["date"] <= posted
                        and duty_day(datetime.fromtimestamp(reply["date"], MYT)).isoformat() == day
                        and not self._work_reply_candidates(db,chat,reference)):
                    self._register_mirror_offer(db, reply, original)
                    anchored = self.mirror_copy(chat, reference, topic)
            if anchored or (reply and not payment_reply):
                offer = anchored
            else:
                if cancel:
                    return "unmatched"
                evidence_mid, evidence_time = (reference,reply["date"]) if payment_reply else (mid,posted)
                offers = db.execute("""SELECT o.* FROM mirror_candidate_status o LEFT JOIN mirror_return_signals s
                         ON s.chat=o.chat AND s.original=o.mid WHERE o.chat=? AND o.topic=? AND o.code=? AND o.day=?
                         AND o.peer_checkin IS NULL
                         AND o.mid<? AND o.posted<=? AND (? IS NULL OR o.amount='' OR o.amount=? OR o.arrival_activity IS NOT NULL) AND ((o.closed IS NULL AND o.deadline>?) OR
                             (? AND ? IS NOT NULL AND o.close_reason='declined' AND o.booking_id IS NULL
                              AND s.sender=? AND s.mid<? AND s.posted<=?)) LIMIT 2""",
                         (chat,topic,code,day,evidence_mid,evidence_time,amount,amount,posted,
                          not decline,amount,sender,evidence_mid,evidence_time)).fetchall()
                if len(offers) > 1:
                    return "ambiguous" if decline else "review"
                offer = offers[0] if offers else None
            if not offer:
                if not (decline or cancel) and db.execute("""SELECT 1 FROM mirror_candidate_status WHERE chat=? AND topic=?
                      AND code=? AND day=? AND close_mid<? AND closed<=? AND booking_id IS NULL AND peer_checkin IS NULL
                      AND (close_reason='declined' OR close_reason IS NULL)
                      AND (? IS NULL OR amount=?) LIMIT 1""",
                      (chat,topic,code,day,mid,posted,amount,amount)).fetchone():
                    return "possible_return"
                return "unmatched"
            if anchored:
                if offer["code"] != code or offer["mid"] >= mid or offer["posted"] > posted:
                    return "observed"
                if cancel and offer["booking_id"]:
                    return "unmatched"  # Preserve normal cancellation even across a shift boundary.
                if offer["day"] != day:
                    return "observed"
                if offer["peer_checkin"] is not None and offer["booking_id"] is None:
                    return "observed" if decline or cancel else "review"
                if offer["closed"] is not None:
                    if mid <= offer["close_mid"] or posted < offer["closed"] or decline:
                        return "observed"
                    if offer["booking_id"]:
                        booking = self.get(offer["booking_id"])
                        if booking.state == "cancelled" and not self.has_work_confirmation(chat,mid):
                            return "review"
                        return "observed"
                    if cancel:
                        db.execute("UPDATE mirror_offers SET close_reason='cancelled' WHERE chat=? AND mid=?",
                                   (chat,offer["mid"]))
                        return "released"
                    if offer["close_reason"] != "declined":
                        return "review"
                if amount and offer["amount"] and amount != offer["amount"] and offer["arrival_activity"] is None:
                    return "review"
            if decline or cancel:
                db.execute("UPDATE mirror_offers SET closed=?,close_mid=?,close_reason=?,closed_by=? WHERE chat=? AND mid=?",
                           (posted,mid,"declined" if decline else "cancelled",sender,chat,offer["mid"]))
                return "released"
            if not anchored and db.execute("""
                SELECT 1 FROM room_requests WHERE chat=:chat AND topic=:topic AND code=:code AND closed=0
                  AND mid<:mid AND posted BETWEEN :oldest AND :posted AND (:amount IS NULL OR amount=:amount)
                UNION ALL SELECT 1 FROM work_extensions WHERE chat=:chat AND topic=:topic AND day=:day
                  AND status='pending' AND message_id<:mid AND posted<=:posted
                UNION ALL SELECT 1 FROM work_outcalls WHERE chat=:chat AND topic=:topic AND code=:code
                  AND original<:mid AND departed IS NOT NULL AND closing>:posted AND booking_id IS NULL AND cancelled=0
                UNION ALL SELECT 1 FROM bookings WHERE code=:code AND target_chat=:chat AND state='sent'
                  AND starts<=:soon AND ends>:start AND (:amount IS NULL OR amount=:amount) LIMIT 1""",
                {"chat":chat, "topic":topic, "code":code, "day":day, "mid":mid, "posted":posted,
                 "oldest":posted-3600, "amount":amount, "soon":stamp+900, "start":stamp}).fetchone():
                return "review"
            if job and db.execute("""SELECT 1 FROM ordinary_visits WHERE chat=? AND topic=? AND day=?
                                      AND code=? AND sender=? AND job=?""",
                                  (chat,topic,day,code,sender,job)).fetchone():
                return "observed"
            end = stamp + offer["minutes"] * 60
            if db.execute(f"""SELECT 1 FROM bookings b WHERE b.code=:code AND b.state IN {OCCUPIED}
                             AND b.ends>:start AND (b.starts<:end OR (b.starts<:buffered AND {IS_OVERNIGHT_BOOKING}))
                             UNION ALL SELECT 1 FROM outcall_travel WHERE code=:code AND starts<:end
                               AND ends>:start LIMIT 1""",
                          {"code":code, "start":stamp, "end":end, "buffered":end+OVERNIGHT_LEAD_SECONDS}).fetchone():
                return "review"
            if self.lookup(chat,offer["mid"]) or db.execute("""SELECT 1 FROM work_ovn_receipts WHERE chat=?
                        AND (message_id=? OR message_id IN (SELECT mid FROM mirror_copies
                            WHERE chat=? AND original=?)) LIMIT 1""",(chat,mid,chat,offer["mid"])).fetchone():
                return "observed"
            bid = db.execute("""INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,
                                target_chat,target_message,state) VALUES(?,?,?,?,?,?,?,?,'sent')""",
                             (chat,offer["mid"],code,stamp,end,amount or offer["amount"],chat,offer["mid"])).lastrowid
            db.execute("""INSERT INTO ovn_booking_tags SELECT ?,?, 'Mirror OVN' FROM mirror_overnights
                WHERE chat=? AND original=?""",(bid,day,chat,offer["mid"]))
            db.execute("""UPDATE mirror_offers SET closed=COALESCE(closed,?), close_mid=COALESCE(close_mid,?),
                          close_reason=COALESCE(close_reason,'started'), booking_id=? WHERE chat=? AND mid=?""",
                       (posted,mid,bid,chat,offer["mid"]))
            db.execute("""INSERT INTO ordinary_visits(chat,mid,topic,code,day,sender,job,posted,booking_id)
                          VALUES(?,?,?,?,?,?,?,?,?)""", (chat,mid,topic,code,day,sender,job or f"mirror:{mid}",posted,bid))
            db.execute("""INSERT INTO work_ovn_receipts SELECT chat,mid,? FROM mirror_copies
                          WHERE chat=? AND original=?""", (bid,chat,offer["mid"]))
            db.execute("INSERT INTO work_ovn_receipts VALUES(?,?,?)",(chat,mid,bid))
            return "started"

    def ordinary_visit(self, message, text):
        request = _ROOM_REQUEST.fullmatch(text)
        package = _WORK_PACKAGE_CHANGE.fullmatch(text)
        visit_text = re.sub(r"[ \t]+#b$", "", text, flags=_FLAGS)
        price_only = re.fullmatch(r"in\s+(?:rm\s*([1-9]\d{0,5})|([1-9]\d{2,5}))", visit_text, _FLAGS)
        bare_in = visit_text.casefold() == "in" or bool(price_only)
        arrived = _NUMBERED_IN.fullmatch(visit_text)
        departed = _NUMBERED_OUT.fullmatch(visit_text)
        bare_out = visit_text.casefold() == "out"
        if not (request or package or arrived or bare_in or departed or bare_out) or not _direct_worker_author(message) or message.get("edit_date"):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        stamp = posted // 60 * 60
        reply = message.get("reply_to_message") or {}
        if reply and (reply.get("chat", {}).get("id") != chat or (source_topic(reply) or 0) != topic):
            return False
        reference = reply.get("message_id")
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes) != 1:
                return False
            code = codes[0]
            if package:
                routed, worker = _local_package_worker(message, package["worker"], code)
                if not routed or self.is_ovn_source(chat, source_topic(message)) or self.is_roster_feed(chat):
                    return False
                try:
                    minutes = duration_minutes(package)
                except OrderError:
                    return False
                db.execute("""INSERT OR IGNORE INTO room_requests(chat,mid,topic,code,posted,amount,minutes,worker_user)
                              VALUES(?,?,?,?,?,?,?,?)""",
                           (chat, mid, topic, code, posted, package["amount"], minutes, worker))
                return True
            if request:
                if request["code"].upper() != code:
                    return False
                db.execute("INSERT OR IGNORE INTO room_requests(chat,mid,topic,code,posted,amount) VALUES(?,?,?,?,?,?)",
                           (chat,mid,topic,code,posted,request["amount"]))
                return True
            job = (arrived or departed)["job"] if arrived or departed else None
            if bare_in:
                job = f"in:{mid}"
            visit = db.execute("""SELECT * FROM ordinary_visits WHERE chat=? AND topic=? AND code=?
                                  AND day=? AND sender=? AND job=?""", (chat,topic,code,day,sender,job)).fetchone()
            if departed or bare_out:
                if not visit and reference:
                    # A check-in without a job number can be checked out by replying to it.
                    visit = db.execute("""SELECT v.* FROM ordinary_visits v WHERE v.chat=? AND v.topic=? AND v.mid=?
                               AND v.code=? AND v.sender=? AND (v.job LIKE 'mirror:%' OR v.job LIKE 'in:%' OR ? IS NULL)""",
                                       (chat,topic,reference,code,sender,job)).fetchone()
                if db.execute("""SELECT 1 FROM ordinary_visits WHERE chat=? AND checkout_mid=?
                        UNION ALL SELECT 1 FROM review_visit_signals v JOIN work_order_reviews r ON r.id=v.case_id
                        WHERE r.chat=? AND v.checkout_mid=? LIMIT 1""", (chat,mid,chat,mid)).fetchone():
                    return True
                if not visit and reference is None:
                    # A standalone Out refers to the sender's one active visit in this
                    # room and topic. An explicit job number must still match a
                    # numbered In, but can complete a visit opened with just In.
                    candidates = db.execute("""SELECT v.* FROM ordinary_visits v
                        JOIN bookings b ON b.id=v.booking_id
                        WHERE v.chat=? AND v.topic=? AND v.code=? AND v.sender=?
                        AND v.checkout_mid IS NULL AND v.mid<? AND v.posted<=?
                        AND b.state='sent' AND b.starts<=? AND b.ends>?
                        AND (? IS NULL OR v.job LIKE 'in:%' OR v.job LIKE 'mirror:%' OR v.job=?)
                        LIMIT 2""", (chat,topic,code,sender,mid,posted,posted,posted,job,job)).fetchall()
                    if len(candidates) > 1:
                        return False
                    visit = candidates[0] if candidates else None
                price = departed["amount"] if departed else None
                pending = db.execute("""SELECT r.id,r.posted FROM work_order_reviews r JOIN review_visit_signals v
                    ON v.case_id=r.id WHERE r.chat=? AND r.group_code=? AND r.day=? AND v.sender=? AND v.topic=?
                    AND v.checkout_mid IS NULL AND r.message_id<? AND r.posted<=? AND r.hold_ends>?
                    AND NOT EXISTS (SELECT 1 FROM work_ovn_receipts p JOIN bookings b ON b.id=p.booking_id
                        WHERE p.chat=r.chat AND p.message_id=r.message_id AND b.code=r.group_code AND b.target_chat=r.chat)
                    AND (? IS NULL OR r.message_id=?) AND (? IS NULL OR v.job IS NULL OR v.job=?)
                    AND (v.job IS NOT NULL OR ? IS NULL OR v.amount IS NULL OR v.amount=?) LIMIT 2""",
                    (chat,code,day,sender,topic,mid,posted,stamp,reference,reference,job,job,price,price)).fetchall()
                # A later confirmed visit for this sender and job supersedes an
                # older mismatched signal when interpreting an unquoted checkout.
                if visit and reference is None and not visit["checkout_mid"]:
                    pending = [case for case in pending if case["posted"] >= visit["posted"]]
                if pending:
                    if len(pending) != 1 or (visit and not visit["checkout_mid"]):
                        return False
                    case_id = pending[0]["id"]
                    db.execute("UPDATE work_order_reviews SET hold_ends=? WHERE id=?", (stamp,case_id))
                    db.execute("UPDATE review_visit_signals SET checkout_mid=? WHERE case_id=?", (mid,case_id))
                    return True
                if (not visit or visit["checkout_mid"] or posted < visit["posted"]
                        or mid <= visit["mid"] or reference is not None and reference != visit["mid"]):
                    return False
                db.execute("UPDATE bookings SET ends=min(ends,max(starts+1,?)) WHERE id=? AND state='sent'",
                           (stamp if stamp > visit["posted"] // 60 * 60 else posted,visit["booking_id"]))
                db.execute("UPDATE ordinary_visits SET checkout_mid=? WHERE chat=? AND mid=?", (mid,chat,visit["mid"]))
                return True
            if visit:
                return True
            amount = arrived["amount"] if arrived else None
            if price_only:
                amount = price_only[1] or price_only[2]
            if db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", (chat,mid)).fetchone():
                return True
            # A bare check-in can consume only one recent, matching request. A direct
            # reply can also identify an older request in the same shift.
            boundary = _timestamp(datetime.combine(date.fromisoformat(day), time(3), MYT))
            oldest = boundary if reference is not None else max(boundary, posted-3600)
            requests = db.execute("""SELECT mid,amount,minutes FROM room_requests WHERE chat=? AND topic=? AND code=?
                                     AND (? IS NULL OR amount=?) AND closed=0 AND mid<? AND posted BETWEEN ? AND ?
                                     AND (minutes IS NULL OR ((? IS NOT NULL OR mid=?) AND (worker_user IS NULL OR worker_user=?)))
                                     AND (? IS NULL OR mid=?) LIMIT 2""",
                                  (chat, topic, code, amount, amount, mid, oldest, posted,
                                   amount, reference, sender, reference, reference)).fetchall()
            if len(requests) > 1:
                return False
            if requests:
                amount = requests[0]["amount"]
            minutes = message.get("_work_minutes") or (requests[0]["minutes"] if requests else None)
            if reference is not None and not requests:
                choices = self._work_reply_candidates(db,chat,reference)
                matches = [r for r in choices if r["code"] == code and r["state"] == "sent" and not r["overnight"]
                           and r["target_chat"] == chat and r["starts"] <= stamp + 3600
                           and (stamp < r["ends"] or db.execute("SELECT 1 FROM booking_waits WHERE booking_id=?",
                                                               (r["id"],)).fetchone())]
                if len(matches) == 1:
                    minutes = minutes or (matches[0]["ends"]-matches[0]["starts"])//60
            else:
                matches = db.execute(f"""SELECT b.* FROM bookings b WHERE b.code=? AND b.target_chat=?
                    AND b.state='sent' AND (b.amount=? OR b.amount='' OR ?) AND b.starts<=?
                    AND (b.ends>? OR EXISTS(SELECT 1 FROM early_wait_intervals ew WHERE ew.booking_id=b.id AND ew.ends>?))
                    AND NOT {IS_OVERNIGHT_BOOKING}
                    AND NOT EXISTS(SELECT 1 FROM work_outcalls o WHERE o.booking_id=b.id)
                    AND NOT EXISTS(SELECT 1 FROM work_extensions e WHERE e.chat=b.source_chat AND e.message_id=b.source_message)
                    LIMIT 2""", (code,chat,amount,amount is None,stamp if requests and not minutes else stamp+900,stamp,stamp)).fetchall()
            confirmed_price = None
            if arrived and amount and reference is None and not requests:
                priced = db.execute(f"""SELECT DISTINCT b.* FROM arrival_prices a JOIN bookings b ON b.id=a.booking_id
                    WHERE a.chat=? AND a.topic=? AND a.desk!=? AND a.price_mid<? AND a.amount=?
                    AND a.price_at BETWEEN ? AND ? AND b.code=? AND b.target_chat=a.chat AND b.state='sent'
                    AND b.starts<=? AND b.ends>? AND NOT {IS_OVERNIGHT_BOOKING}
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                    AND NOT EXISTS(SELECT 1 FROM ordinary_arrivals o WHERE o.chat=a.chat AND o.mid=a.mid AND o.worker!=?)
                    AND NOT EXISTS(SELECT 1 FROM arrival_prices later WHERE later.chat=a.chat AND later.topic=a.topic
                        AND later.booking_id=a.booking_id AND later.mid>a.mid AND later.mid<?) LIMIT 2""",
                    (chat,topic,sender,mid,amount,posted-900,posted,code,stamp+900,stamp,sender,mid)).fetchall()
                if priced:
                    if len({r["id"] for r in [*matches,*priced]}) != 1:
                        return False
                    matches = priced
                    confirmed_price = amount
                    minutes = minutes or (priced[0]["ends"]-priced[0]["starts"])//60
            quoted_mid = None
            if not matches and not requests and (arrived or bare_in):
                # A single-worker overnight can be checked in at either its
                # base price or its total. Shared orders require the member price.
                matches = db.execute(f"""SELECT b.* FROM bookings b LEFT JOIN ovn_order_members m ON m.booking_id=b.id
                    LEFT JOIN ovn_orders o ON o.order_key=m.order_key WHERE b.target_chat=? AND b.code=?
                    AND {IS_OVERNIGHT_BOOKING}
                    AND b.state='sent' AND b.starts BETWEEN ? AND ? AND b.ends>?
                    AND (? IS NULL OR b.amount=? OR (CAST(? AS INTEGER) IN (o.base_rm, o.total_rm) AND NOT EXISTS
                        (SELECT 1 FROM ovn_order_members x WHERE x.order_key=m.order_key AND x.booking_id!=b.id)))
                    AND (? IS NULL OR EXISTS (SELECT 1 FROM work_ovn_receipts w WHERE w.chat=? AND w.booking_id=b.id
                        AND w.message_id=?))
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id) LIMIT 2""",
                    (chat,code,stamp-3600,stamp+(3600 if amount else 900),stamp,amount,amount,amount,reference,chat,reference)).fetchall()
                if len(matches)==1:
                    minutes = (matches[0]["ends"]-matches[0]["starts"])//60
            if not matches and not requests and not reference and arrived and amount:
                matches = db.execute(f"""SELECT DISTINCT b.* FROM ordinary_arrivals a
                    JOIN bookings b ON b.id=a.booking_id WHERE a.chat=? AND a.topic=? AND a.worker=?
                    AND a.mid<? AND a.posted BETWEEN ? AND ? AND b.target_chat=a.chat AND b.code=?
                    AND b.amount=? AND b.starts BETWEEN ? AND ? AND b.state='sent'
                    AND NOT {IS_OVERNIGHT_BOOKING}
                    AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id) LIMIT 2""",
                    (chat,topic,sender,mid,posted-3600,posted,code,amount,stamp,stamp+3600)).fetchall()
                if len(matches) == 1:
                    minutes = (matches[0]["ends"]-matches[0]["starts"])//60
            if not matches and not requests and reference and not choices and 0 < reference < mid:
                # A native check-in replying to a missed original can recover it
                # atomically, using the same parser and arrival window as a known order.
                order = _quoted_work_order(message, reply, room_code=code)
                if order and order.code == code and Decimal(order.amount) > 0:
                    scheduled = _timestamp(order.start)
                    duration = order.minutes or 60
                    if scheduled <= stamp + 3600 and stamp < scheduled + duration * 60:
                        quoted_mid = reference
                        amount = order.amount
                        minutes = minutes or duration
            if not matches and not requests and not reference and visit_text.casefold() == "in":
                # A second plain IN during a checked-in outcall acknowledges that visit.
                # Keep its original duration and cancellation anchor.
                active = db.execute("""SELECT o.booking_id FROM work_outcalls o JOIN bookings b ON b.id=o.booking_id
                    WHERE o.chat=? AND o.topic=? AND o.code=? AND o.cancelled=0 AND b.state='sent'
                    AND b.starts<=? AND b.ends>? LIMIT 2""", (chat,topic,code,stamp,stamp)).fetchall()
                if len(active) == 1:
                    db.execute("INSERT OR IGNORE INTO work_ovn_receipts(chat,message_id,booking_id) VALUES(?,?,?)",
                               (chat,mid,active[0][0]))
                    return True
            if len(matches) > 1 or not (matches or requests or quoted_mid):
                return False
            if minutes and db.execute("""SELECT 1 FROM outcall_travel WHERE code=? AND starts<? AND ends>?
                    LIMIT 1""",(code,stamp+minutes*60,stamp)).fetchone():
                return False
            if matches:
                row = matches[0]
                bid = row["id"]
                if db.execute("SELECT 1 FROM ordinary_visits WHERE booking_id=?", (bid,)).fetchone():
                    return False
                seconds = minutes * 60 if minutes else row["ends"] - row["starts"]
                db.execute("UPDATE bookings SET starts=?,ends=?,amount=coalesce(?,amount) WHERE id=?",
                           (stamp,stamp+seconds,confirmed_price or (amount if not row["amount"] else None),bid))
            else:
                original = requests[0]["mid"] if requests else quoted_mid
                if self.lookup(chat, original) or db.execute(
                        "SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", (chat,original)).fetchone():
                    return False
                bid = db.execute("""INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,
                    target_chat,target_message,state) VALUES(?,?,?,?,?,?,?,?,'sent')""",
                    (chat,original,code,stamp,stamp+(minutes or 60)*60,amount,chat,original)).lastrowid
            self._open_early_shift(db,bid,stamp)
            db.execute("UPDATE early_bookings SET status='started' WHERE booking_id=?", (bid,))
            if requests:
                original = requests[0]["mid"]
                db.execute("UPDATE room_requests SET closed=1 WHERE chat=? AND mid=?", (chat,original))
                db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)", (chat,original,bid))
            db.execute("INSERT INTO ordinary_visits(chat,mid,topic,code,day,sender,job,posted,booking_id) VALUES(?,?,?,?,?,?,?,?,?)",
                       (chat,mid,topic,code,day,sender,job,posted,bid))
            db.execute("INSERT INTO work_ovn_receipts VALUES(?,?,?)", (chat,mid,bid))
            return True

    @staticmethod
    def _remember_started_visit(db, booking, chat, mid, topic, posted, sender, job):
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        db.execute("""INSERT OR IGNORE INTO ordinary_visits(chat,mid,topic,code,day,sender,job,posted,booking_id)
                      VALUES(?,?,?,?,?,?,?,?,?)""",
                   (chat,mid,topic,booking.code,day,sender,job or f"in:{mid}",posted,booking.id))

    def start_extension(self, chat, mid, topic, posted, reply_mid, *, sender=None, job=None):
        # Calendar precision is one minute, matching the time printed on the human's check-in.
        start = posted // 60 * 60
        day = duty_day(datetime.fromtimestamp(posted, MYT)).isoformat()
        with self._write() as db:
            event = (chat, mid)
            if db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", event).fetchone():
                return Result("duplicate")
            pending = db.execute(
                """SELECT e.* FROM work_extensions e JOIN routes r ON r.code=e.code AND r.target=e.chat
                   WHERE e.chat=? AND e.topic=? AND e.day=? AND e.status='pending'
                   AND e.message_id<? AND e.posted<=? ORDER BY e.message_id""",
                (chat, topic, day, mid, posted),
            ).fetchall()
            if not pending:
                return Result("unmatched")
            # A native reply can disambiguate multiple pending extensions. A reply to an
            # already handled extension must never activate some other customer's new one.
            if reply_mid is not None and db.execute(
                    "SELECT 1 FROM work_extensions WHERE chat=? AND message_id=?", (chat, reply_mid)).fetchone():
                pending = [row for row in pending if row["message_id"] == reply_mid]
                if not pending:
                    return Result("unmatched")
            db.execute("INSERT INTO work_ovn_receipts(chat,message_id) VALUES(?,?)", event)
            if len(pending) != 1:
                return Result("ambiguous")
            ext = pending[0]
            end = start + ext["minutes"] * 60
            # Check-in is an actual start. Keep both appointments when a later booking
            # or its OVN preparation overlaps, and flag the conflict in the work group.
            conflict = db.execute(
                f"""SELECT 1 FROM bookings b WHERE b.code=? AND b.state IN {OCCUPIED}
                    AND b.starts>=? AND b.ends>? AND (
                        b.starts<? OR (b.starts<? AND {IS_OVERNIGHT_BOOKING})
                    ) LIMIT 1""", (ext["code"], start, start, end, end + OVERNIGHT_LEAD_SECONDS),
            ).fetchone()
            bid = db.execute(
                """INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,target_chat,target_message,state)
                   VALUES(?,?,?,?,?,?,?,?,'sent')""",
                (chat, ext["message_id"], ext["code"], start, end, ext["amount"], chat, mid),
            ).lastrowid
            db.execute("UPDATE work_extensions SET status='started' WHERE chat=? AND message_id=?",
                       (chat, ext["message_id"]))
            db.execute("UPDATE work_ovn_receipts SET booking_id=? WHERE chat=? AND message_id=?", (bid, chat, mid))
            booking = self.get(bid)
            if sender:
                self._remember_started_visit(db, booking, chat, mid, topic, posted, sender, job)
            return Result("conflict" if conflict else "started", booking)

    def record_work_overnight(self, chat, mid, order):
        """Accept an already-arranged job at its destination; never dispatch it again."""
        start = _timestamp(order.start)
        end = start + order.minutes * 60
        total = order.base + order.supplement
        order_key = f"work:{chat}:{mid}"
        with self._write() as db:
            if self.get_route(order.code) != chat:
                return "wrong_group"
            # Remember the original decision even if a later cancellation frees the same slot.
            if not db.execute("INSERT OR IGNORE INTO work_ovn_receipts(chat,message_id) VALUES(?,?)",
                              (chat, mid)).rowcount:
                return "duplicate"
            previous = self.lookup(chat, mid)
            if previous:
                db.execute("UPDATE work_ovn_receipts SET booking_id=? WHERE chat=? AND message_id=?",
                           (previous.id, chat, mid))
                return "duplicate"
            # Only an exact overnight record can be a copy of this commercial order.
            existing = db.execute(f"""SELECT b.* FROM bookings b WHERE code=? AND starts=? AND ends=?
                    AND state IN {OCCUPIED} AND {IS_OVERNIGHT_BOOKING} ORDER BY id""",
                    (order.code,start,end)).fetchall()
            if len(existing)>1:
                return "conflict"
            if existing:
                booking = existing[0]
                bid = booking["id"]
                header = db.execute(
                    "SELECT o.* FROM ovn_orders o JOIN ovn_order_members m USING(order_key) WHERE m.booking_id=?",
                    (bid,),
                ).fetchone()
                if header:
                    identical = (header["agent"].casefold() == order.agent.casefold()
                                 and header["base_rm"] == order.base and header["supplement_rm"] == order.supplement
                                 and "".join(header["service"].split()).casefold() == "".join(order.service.split()).casefold())
                    if identical:
                        db.execute("UPDATE work_ovn_receipts SET booking_id=? WHERE chat=? AND message_id=?",
                                   (bid, chat, mid))
                    return "duplicate" if identical else "conflict"
                # An explicit SP overnight reservation can gain its commercial
                # detail at the destination. Its delivery state stays with SP.
                if (not booking["amount"] or Decimal(booking["amount"]) != total or not db.execute(
                        "SELECT 1 FROM ovn_booking_tags WHERE booking_id=?", (bid,)).fetchone()):
                    return "conflict"
            else:
                bid = db.execute(
                    "INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,target_chat,target_message,state) "
                    "VALUES(?,?,?,?,?,?,?,?,'sent')", (chat, mid, order.code, start, end, str(total), chat, mid),
                ).lastrowid
            db.execute(
                "INSERT INTO ovn_orders(order_key,duty_day,agent,origin,service,base_rm,supplement_rm,total_rm) "
                "VALUES(?,?,?,?,?,?,?,?)", (order_key, duty_day(order.start).isoformat(), order.agent,
                                            "worker group", order.service, order.base, order.supplement, total),
            )
            db.execute("INSERT INTO ovn_order_members(booking_id,order_key) VALUES(?,?)", (bid, order_key))
            self._remember_work_original(db, order_key, order)
            db.execute("UPDATE work_ovn_receipts SET booking_id=? WHERE chat=? AND message_id=?", (bid, chat, mid))
            return "recorded"

    def record_work_pair(self, chat, mid, pair):
        """Commit both workers together; one native receipt identifies only the local worker."""
        start = _timestamp(pair.start)
        end = start + pair.minutes * 60
        day = duty_day(pair.start).isoformat()
        with self._write() as db:
            routes = {code: self.get_route(code) for code in pair.codes}
            if None in routes.values() or chat not in routes.values():
                return "wrong_group"
            if db.execute("SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=?", (chat, mid)).fetchone():
                return "duplicate"
            db.execute("INSERT INTO work_ovn_receipts(chat,message_id) VALUES(?,?)", (chat, mid))
            overlaps = db.execute(
                f"""SELECT b.*, COALESCE(m.order_key,p.order_key) AS group_key FROM bookings b
                    LEFT JOIN ovn_order_members m ON m.booking_id=b.id
                    LEFT JOIN pending_ovn_pair_members p ON p.booking_id=b.id
                    WHERE b.code IN (?,?) AND b.starts=? AND b.ends=? AND b.state IN {OCCUPIED}
                      AND COALESCE(m.order_key,p.order_key) IS NOT NULL""", (*pair.codes, start, end),
            ).fetchall()
            if overlaps:
                key = overlaps[0]["group_key"]
                if not key or any(r["group_key"] != key or r["starts"] != start or r["ends"] != end for r in overlaps):
                    return "conflict"
                # Include cancelled members to identify the original pair without rebooking them.
                members = db.execute(
                    """SELECT b.* FROM bookings b WHERE id IN (
                       SELECT booking_id FROM ovn_order_members WHERE order_key=?
                       UNION SELECT booking_id FROM pending_ovn_pair_members WHERE order_key=?) ORDER BY id""", (key,key),
                ).fetchall()
                if len(members) != 2 or {r["code"] for r in members} != set(pair.codes) or any(
                        r["starts"] != start or r["ends"] != end or routes[r["code"]] != r["target_chat"] for r in members):
                    return "conflict"
                ids = {r["code"]:r["id"] for r in members}
            else:
                if pair.amounts and db.execute(
                        """WITH members AS (
                               SELECT * FROM ovn_order_members UNION ALL
                               SELECT booking_id,order_key FROM pending_ovn_pair_members
                           ) SELECT 1 FROM members m JOIN bookings b ON b.id=m.booking_id
                           WHERE b.code IN (?,?) AND b.starts=? AND b.ends=? AND b.state IN ('cancelled','rejected')
                           GROUP BY m.order_key HAVING COUNT(DISTINCT b.code)=2 LIMIT 1""",
                        (*pair.codes,start,end)).fetchone():
                    return "inactive"
                key = f"work-pair:{chat}:{mid}"
                ids = {}
                for code in pair.codes:
                    # The local message is an anchor only for its own group. Source zero with a
                    # unique internal number records the sibling without inventing a Telegram post.
                    bid = db.execute(
                        """INSERT INTO bookings(source_chat,source_message,code,starts,ends,amount,target_chat,state)
                           VALUES(0,(SELECT MIN(COALESCE(MIN(source_message),0),0)-1 FROM bookings WHERE source_chat=0),
                                  ?,?,?,'',?,'sent')""", (code,start,end,routes[code]),
                    ).lastrowid
                    ids[code] = bid
                    db.execute("INSERT INTO pending_ovn_pair_members VALUES(?,?,?,?)", (bid,key,day,pair.agent))
            header = db.execute("SELECT * FROM ovn_orders WHERE order_key=?", (key,)).fetchone()
            pending = db.execute("SELECT agent FROM pending_ovn_pair_members WHERE order_key=? LIMIT 1", (key,)).fetchone()
            old_agent = header["agent"] if header else pending["agent"]
            agent_known = bool(old_agent and old_agent != "未注明")
            if pair.agent and agent_known and old_agent.casefold() != pair.agent.casefold():
                return "conflict"
            agent = old_agent if agent_known else pair.agent
            if pair.amounts:
                a, b, fee, total = pair.amounts
                if header:
                    if (header["base_rm"], header["supplement_rm"], header["total_rm"]) != (a+b, fee, total):
                        return "conflict"
                    if header["origin"] == "working group pair":
                        shares = dict(zip(pair.codes, (a,b)))
                        if ("".join(header["service"].split()).casefold() != "".join(pair.service.split()).casefold()
                                or any(r["amount"] != str(shares[r["code"]]) for r in members)):
                            return "conflict"
                else:
                    db.execute("INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?)",
                               (key, day, agent, "working group pair", pair.service, a+b, fee, total))
                    db.execute("INSERT INTO ovn_order_members SELECT booking_id,order_key FROM pending_ovn_pair_members "
                               "WHERE order_key=?", (key,))
                    db.execute("DELETE FROM pending_ovn_pair_members WHERE order_key=?", (key,))
                    for code, price in zip(pair.codes, pair.amounts[:2]):
                        db.execute("UPDATE bookings SET amount=? WHERE id=?", (str(price), ids[code]))
            if pair.agent and not agent_known:
                if header:
                    db.execute("UPDATE ovn_orders SET agent=? WHERE order_key=?", (pair.agent,key))
                else:
                    db.execute("UPDATE pending_ovn_pair_members SET agent=? WHERE order_key=?", (pair.agent,key))
            local = [ids[code] for code in pair.codes if routes[code] == chat]
            if len(local) == 1:
                db.execute("UPDATE work_ovn_receipts SET booking_id=? WHERE chat=? AND message_id=?", (local[0],chat,mid))
            self._remember_work_original(db, key, pair)
            if not header and pair.amounts is None:
                return "pending"
            return "recorded"

    def has_work_confirmation(self, chat, mid):
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM work_ovn_receipts WHERE chat=? AND message_id=? AND booking_id IS NOT NULL", (chat, mid),
            ).fetchone() is not None

    def set_roster_feed(self, chat_id, sender_id, sender_is_chat):
        with self._write() as db:
            db.execute(
                "INSERT OR REPLACE INTO roster_feed (id,chat,sender,sender_is_chat) "
                "VALUES (1,?,?,?)", (chat_id, sender_id, sender_is_chat)
            )

    def is_roster_feed(self, chat_id, sender_id=None, sender_is_chat=None):
        """Match the group, including calls that still pass legacy sender metadata."""
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM roster_feed WHERE chat=?", (chat_id,)
            ).fetchone() is not None

    @staticmethod
    def _replace_duty(db, day_key, codes, windows=None, overnight=None):
        db.execute("DELETE FROM duty_windows WHERE day=?", (day_key,))
        db.execute("DELETE FROM duty_members WHERE day=?", (day_key,))
        if codes is None:
            db.execute("DELETE FROM duty_days WHERE day=?", (day_key,))
            db.execute("DELETE FROM duty_overnight WHERE day=?", (day_key,))
            return
        roster = {_code(code) for code in codes}
        db.execute("INSERT OR IGNORE INTO duty_days VALUES (?)", (day_key,))
        db.executemany("INSERT INTO duty_members (day,code) VALUES (?,?)",
                       [(day_key, code) for code in roster])
        if windows is not None:
            if {_code(code) for code in windows} != roster:
                raise ValueError("排班时间与工作编号不一致")
            rows = [(day_key, _code(code), _timestamp(start), _timestamp(end))
                    for code, (start, end) in windows.items()]
            db.executemany("INSERT INTO duty_windows (day,code,starts,ends) VALUES (?,?,?,?)", rows)
        if overnight is not None:
            Ledger._store_overnight(db, day_key, roster, windows, overnight)
        else:
            # Compact updates include only codes. Keep same-day flags and hours of
            # retained workers, and don't infer them for anyone newly added.
            db.execute("DELETE FROM duty_overnight WHERE day=? AND code NOT IN "
                       "(SELECT code FROM duty_members WHERE day=?)", (day_key, day_key))

    @staticmethod
    def _store_overnight(db, day_key, roster, windows, overnight):
        if windows is None or set(overnight) != roster or set(windows) != roster:
            raise ValueError("过夜名单需要每个当班编号的国旗和开工时间。")
        rows = [(day_key, code, flags, eligible, _timestamp(windows[code][0]), _timestamp(windows[code][1]))
                for code, (flags, eligible) in overnight.items()]
        db.execute("DELETE FROM duty_overnight WHERE day=?", (day_key,))
        db.executemany("INSERT INTO duty_overnight VALUES (?,?,?,?,?,?)", rows)

    def set_duty(self, day: date, codes: list[str]):
        with self._write() as db:
            key = day.isoformat()
            self._replace_duty(db, key, codes)
            db.execute("UPDATE duty_update_cursor SET source_chat=NULL WHERE day=?", (key,))

    def roster_post_day(self, source_chat: int, sent_at: int, message_id: int) -> date | None:
        with self._lock:
            row = self._db.execute(
                "SELECT day FROM duty_posts WHERE chat=? AND sent_at=? AND message_id=?",
                (source_chat, sent_at, message_id),
            ).fetchone()
            return date.fromisoformat(row["day"]) if row else None

    def import_duty(self, day: date, codes: list[str] | None, sent_at: int,
                    message_id: int, revision: int, *, windows=None, source_chat=None,
                    check_feed=False, overnight=None) -> bool:
        key = day.isoformat()
        stamp = (sent_at, message_id, revision)
        with self._write() as db:
            # A rebind can occur between parsing a post and acquiring the write lock.
            if check_feed and not self.is_roster_feed(source_chat):
                return False
            if source_chat is not None:
                post = (source_chat, sent_at, message_id)
                last = db.execute(
                    "SELECT day,revision FROM duty_posts WHERE chat=? AND sent_at=? AND message_id=?", post
                ).fetchone()
                if last and last["revision"] >= revision:
                    # An unchanged current bulletin can supply flags after the upgrade.
                    if (last["day"] == key and last["revision"] == revision and check_feed
                            and overnight and windows is not None):
                        return self._backfill_overnight(db, key, post, revision, windows, overnight)
                    return False
                if last and last["day"] != key:
                    # Moving this post only retracts the old day if it still owns that day.
                    owned = db.execute(
                        "UPDATE duty_update_cursor SET revision=?,source_chat=NULL "
                        "WHERE day=? AND source_chat=? AND sent_at=? AND message_id=?",
                        (revision, last["day"], *post),
                    ).rowcount
                    if owned:
                        self._replace_duty(db, last["day"], None)
                db.execute("INSERT OR REPLACE INTO duty_posts VALUES (?,?,?,?,?)", (*post, key, revision))
            previous = db.execute(
                "SELECT sent_at,message_id,revision FROM duty_update_cursor WHERE day=?", (key,)
            ).fetchone()
            if previous is not None and stamp <= tuple(previous):
                return False
            self._replace_duty(db, key, codes, windows, overnight)
            db.execute("INSERT OR REPLACE INTO duty_update_cursor "
                       "(day,sent_at,message_id,revision,source_chat) VALUES (?,?,?,?,?)",
                       (key, *stamp, source_chat))
            return True

    def _backfill_overnight(self, db, key, post, revision, windows, overnight):
        if db.execute("SELECT 1 FROM duty_overnight WHERE day=? LIMIT 1", (key,)).fetchone():
            return False
        owner = db.execute("SELECT 1 FROM duty_update_cursor WHERE day=? AND source_chat=? "
                           "AND sent_at=? AND message_id=? AND revision=?", (key, *post, revision)).fetchone()
        if not owner:
            return False
        recorded = {tuple(row) for row in db.execute(
            "SELECT code,starts,ends FROM duty_windows WHERE day=?", (key,)
        )}
        expected = {(code, _timestamp(start), _timestamp(end)) for code, (start, end) in windows.items()}
        if recorded != expected:
            return False
        self._store_overnight(db, key, set(windows), windows, overnight)
        return True

    def reported_times_before_roster(self, day, code=None):
        """Show current room reports without promoting them to roster membership or OVN eligibility."""
        with self._lock:
            return self._db.execute("""
                WITH reports AS (
                    SELECT day,code,chat,revision AS updated,message_id AS mid,
                           coalesce(retrospective_start,ends) AS opens FROM work_resume_updates WHERE day=:day
                    UNION ALL
                    SELECT day,code,chat,CASE WHEN pending=0 AND last_mid>mid THEN ends ELSE posted END,
                           max(mid,last_mid),CASE WHEN pending=0 AND last_mid>0 THEN ends END
                    FROM room_delays WHERE day=:day
                ), ranked AS (
                    SELECT reports.*,row_number() OVER (PARTITION BY reports.code ORDER BY mid DESC,updated DESC) AS rank
                    FROM reports JOIN routes ON routes.target=reports.chat AND routes.code=reports.code
                )
                SELECT r.code,r.opens,(SELECT o.flags FROM duty_overnight o WHERE o.code=r.code AND o.day<r.day
                                       ORDER BY day DESC LIMIT 1) AS flags
                FROM ranked r WHERE rank=1 AND opens IS NOT NULL AND (:code IS NULL OR r.code=:code)
                  AND NOT EXISTS (SELECT 1 FROM duty_days WHERE day=r.day)
                  AND NOT EXISTS (SELECT 1 FROM effective_shift_ends s WHERE s.day=r.day AND s.code=r.code)
                ORDER BY opens,r.code""", {"day":day.isoformat(),"code":code}).fetchall()

    def read_duty(self, day: date) -> list[str] | None:
        with self._lock:
            rows = self._db.execute(
                "SELECT code FROM duty_days LEFT JOIN duty_members USING (day) "
                "WHERE day=? ORDER BY code",
                (day.isoformat(),),
            ).fetchall()
            if not rows:
                return None
            return [row["code"] for row in rows if row["code"] is not None]

    def available_codes(self, start, minutes) -> list[str] | None:
        """Return on-duty, routed codes free throughout, or None for missing rosters."""
        rows = self.available_code_flags(start, minutes)
        return None if rows is None else [code for code, _ in rows]

    def available_code_flags(self, start, minutes, *, as_of=None) -> list[tuple[str, str | None]] | None:
        """Include flags recorded for the duty day on which the requested interval starts."""
        if not _duration(minutes):
            raise ValueError("查询时长必须是正整数分钟")
        begin = _timestamp(as_of or start)
        end = start.astimezone(_LEDGER_MYT) + timedelta(minutes=minutes)
        finish = _timestamp(end)
        overnight_cutoff = finish + OVERNIGHT_LEAD_SECONDS
        first_day = duty_day(start)
        last_day = duty_day(end - timedelta(microseconds=1))
        span = (first_day.isoformat(), last_day.isoformat())
        days_needed = (last_day - first_day).days + 1
        with self._lock:
            # The NULL row distinguishes a missing roster from a complete, empty result.
            # Keeping both checks in one statement gives them the same SQLite snapshot.
            rows = self._db.execute(
                f"""WITH days AS (
                        SELECT day, CAST(strftime('%s', day || 'T03:00:00+08:00') AS INTEGER) AS boundary
                        FROM duty_days WHERE day BETWEEN ? AND ?
                    ), segments AS (
                        SELECT day, MAX(?, boundary) AS starts, MIN(?, boundary+86400) AS ends FROM days
                    )
                    SELECT NULL AS code, NULL AS flags WHERE (SELECT COUNT(*) FROM days) < ?
                    UNION ALL
                    SELECT duty_members.code, (
                        SELECT flags FROM duty_overnight o WHERE o.day=? AND o.code=duty_members.code
                    ) AS flags
                    FROM segments JOIN duty_members USING (day)
                    JOIN routes USING (code) LEFT JOIN duty_windows AS w USING (day, code)
                    LEFT JOIN effective_shift_ends AS s USING (day, code)
                    LEFT JOIN room_shift_starts a USING (day,code)
                    LEFT JOIN duty_ovn_only AS restricted USING (day,code)
                    WHERE (w.code IS NULL OR (min(w.starts,coalesce(a.opens,w.starts)) <= segments.starts
                                              AND w.ends >= segments.ends))
                    AND (s.ended_at IS NULL OR segments.ends <= s.ended_at)
                    AND (restricted.posted IS NULL OR segments.ends <= restricted.posted)
                    AND NOT EXISTS (
                        SELECT 1 FROM availability_blocks p WHERE p.code=duty_members.code
                          AND p.starts<segments.ends AND p.ends>segments.starts
                    )
                    AND NOT EXISTS (SELECT 1 FROM pending_ovn_references v WHERE v.code=duty_members.code
                        AND v.starts-{OVERNIGHT_LEAD_SECONDS}<segments.ends AND v.starts+60*v.minutes>segments.starts)
                    AND NOT EXISTS (
                        SELECT 1 FROM bookings
                        WHERE bookings.code = duty_members.code AND {OVERLAPS_BOOKING}
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM bookings b WHERE b.code=duty_members.code AND b.state IN {OCCUPIED}
                        AND b.starts > ? AND b.starts < ? AND {IS_OVERNIGHT_BOOKING}
                    )
                    GROUP BY duty_members.code HAVING COUNT(*) = ?
                    ORDER BY code""",
                (*span, begin, finish, days_needed, first_day.isoformat(), finish, begin, begin, overnight_cutoff, days_needed),
            ).fetchall()
            if rows and rows[0]["code"] is None:
                return None
            return [(row["code"], row["flags"]) for row in rows]

    def available_starts(self, start, minutes, *, through_close=False, as_of=None) -> list[tuple[str, str | None, int]] | None:
        """Find the first free slot per worker, optionally ending every slot at shift change."""
        day = duty_day(start)
        begin = _timestamp(start)
        close = _timestamp(datetime.combine(day + timedelta(days=1), time(3), _LEDGER_MYT))
        # Evaluate the current list and all future starts against one ledger snapshot.
        with self.read_snapshot():
            ready = self.available_code_flags(start, minutes, as_of=as_of)
            if ready is None:
                return None
            earliest = {code: (code, flags, begin) for code, flags in ready}
            # A blocked worker can first become available at a shift start or checkout.
            # Round up to a whole minute, matching the granularity of /now and /times.
            events = self._db.execute(
                f"""WITH staff AS (
                        SELECT code FROM duty_members JOIN routes USING (code) WHERE day=:day
                    ), events(stamp) AS (
                        SELECT w.starts FROM duty_windows w JOIN staff USING (code)
                        WHERE w.day=:day AND w.starts>:now AND w.starts<:close
                        UNION ALL
                        SELECT p.ends FROM availability_blocks p JOIN staff USING (code)
                        WHERE p.ends>:now AND p.ends<:close
                        UNION ALL
                        SELECT v.starts+v.minutes*60 FROM pending_ovn_references v JOIN staff USING(code)
                        WHERE v.starts+v.minutes*60>:now AND v.starts+v.minutes*60<:close
                        UNION ALL
                        SELECT a.opens FROM room_shift_starts a JOIN staff USING (code)
                        WHERE a.day=:day AND a.opens>:now AND a.opens<:close
                        UNION ALL
                        SELECT b.ends FROM bookings b JOIN staff USING (code)
                        WHERE b.state IN {OCCUPIED} AND b.ends>:now AND b.ends<:close
                    )
                    SELECT DISTINCT ((stamp+59)/60)*60 AS slot FROM events WHERE ((stamp+59)/60)*60<:close
                    ORDER BY slot""",
                {"day": day.isoformat(), "now": begin, "close": close},
            )
            for (slot,) in events:
                candidate = datetime.fromtimestamp(slot, _LEDGER_MYT)
                slot_minutes = (close - slot) // 60 if through_close else minutes
                available = self.available_code_flags(candidate, slot_minutes)
                if available is None:
                    break  # This and all later intervals require a missing subsequent roster.
                for code, flags in available:
                    earliest.setdefault(code, (code, flags, slot))
        return list(earliest.values())

    def worker_schedule(self, code: str, day: date, *, as_of=None) -> WorkerSchedule:
        """List an operating day's free time and active appointments without order details."""
        key = _code(code)
        opening = _timestamp(datetime.combine(day, time(11), _LEDGER_MYT))
        closing = _timestamp(datetime.combine(day + timedelta(days=1), time(3), _LEDGER_MYT))
        with self.read_snapshot():
            shift = self._db.execute(
                """SELECT r.code AS bound, d.day AS roster, m.code AS member,
                          min(w.starts,coalesce(a.opens,w.starts)) AS starts, w.ends, s.ended_at, o.flags,
                          (restricted.posted/60)*60 AS ovn_only_from
                   FROM (SELECT ? AS day, ? AS code) AS query
                   LEFT JOIN routes r USING (code)
                   LEFT JOIN duty_days d USING (day)
                   LEFT JOIN duty_members m USING (day,code)
                   LEFT JOIN duty_overnight o USING (day,code)
                   LEFT JOIN duty_windows w USING (day,code)
                   LEFT JOIN effective_shift_ends s USING (day,code)
                   LEFT JOIN room_shift_starts a USING (day,code)
                   LEFT JOIN duty_ovn_only restricted USING (day,code)""",
                (day.isoformat(), key),
            ).fetchone()
            if shift["bound"] is None:
                return WorkerSchedule("unknown", (), None)
            bookings = self._db.execute(
                f"""SELECT b.starts, b.ends, {IS_OVERNIGHT_BOOKING} AS overnight,
                    (SELECT min(checked) FROM (
                        SELECT v.posted AS checked FROM ordinary_visits v WHERE v.booking_id=b.id
                        UNION ALL SELECT a.posted FROM booking_attendance a WHERE a.booking_id=b.id
                        UNION ALL SELECT b.starts FROM work_outcalls o WHERE o.booking_id=b.id AND o.cancelled=0
                        UNION ALL SELECT b.starts FROM work_extensions e WHERE e.chat=b.source_chat
                            AND e.message_id=b.source_message AND e.status='started') WHERE checked<=? AND b.starts<=?) AS working_from
                    FROM bookings b WHERE b.code=? AND b.state IN {OCCUPIED}
                    AND b.ends>? AND b.starts<?
                    UNION ALL SELECT starts,ends,0,CASE WHEN starts<=? THEN starts END FROM checkin_holds
                    WHERE code=? AND ends>? AND starts<? ORDER BY starts,ends""",
                (as_of, as_of, key, opening, closing + OVERNIGHT_LEAD_SECONDS, as_of, key, opening, closing),
            ).fetchall()
            pauses = self._db.execute(
                "SELECT starts,ends FROM work_pauses WHERE code=? AND ends>? AND starts<?",
                (key, opening, closing),
            ).fetchall()
            trips = self._db.execute(
                "SELECT starts,ends,kind FROM outcall_travel WHERE code=? AND ends>? AND starts<?",
                (key, opening, closing),
            ).fetchall()

            mirrors = self._db.execute("""
                SELECT starts,ends FROM mirror_wait_intervals
                WHERE code=? AND day=? AND ends>starts AND ends>? AND starts<?""",
                (key,day.isoformat(),opening,closing)).fetchall()

        status = "ok"
        if shift["roster"] is None:
            status = "missing_roster"
        elif shift["member"] is None:
            status = "off_duty"
        cursor = max(opening, shift["starts"] or opening)
        shift_end = min(closing, shift["ends"] or closing, shift["ended_at"] or closing)
        if status != "ok":
            shift_end = opening

        overnight_starts = [r["starts"] for r in bookings if r["overnight"]]
        slots = []

        def add_gap(start, end):
            if start >= end:
                return
            # A short ordinary booking can split the next OVN's preparation time.
            next_ovn = bisect_right(overnight_starts, start)
            free_end = end
            if next_ovn < len(overnight_starts):
                free_end = max(start, min(end, overnight_starts[next_ovn] - OVERNIGHT_LEAD_SECONDS))
            ordinary_end = free_end if shift["ovn_only_from"] is None else min(free_end, shift["ovn_only_from"])
            if start < ordinary_end:
                slots.append(("free", start, ordinary_end))
            only_start = max(start, ordinary_end)
            if only_start < free_end:
                slots.append(("ovn_only", only_start, free_end))
            if free_end < end:
                slots.append(("buffer", free_end, end))

        visible_pauses = ((max(p["starts"], cursor), min(p["ends"], shift_end)) for p in pauses)
        visible_trips = ((max(t["starts"], opening), min(t["ends"], closing), t["kind"]) for t in trips)
        waits = ((max(m["starts"], cursor), min(m["ends"], shift_end), "mirror") for m in mirrors)
        for kind, starts, ends in _schedule_occupied(bookings, visible_pauses, (*visible_trips, *waits)):
            add_gap(cursor, min(starts, shift_end))
            if starts < closing:
                slots.append((kind, starts, ends))
            cursor = max(cursor, ends)
        add_gap(cursor, shift_end)
        return WorkerSchedule(status, tuple(slots), shift["ended_at"], shift["flags"])

    def upcoming(self, code, since):
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM bookings WHERE state IN {OCCUPIED} AND code=? "
                "AND ends > ? ORDER BY starts, id",
                (_code(code), _timestamp(since)),
            ).fetchall()
            return [_booking(row) for row in rows]

    def overnight_orders(self, day: date) -> list[OvernightOrder]:
        # Read headers and members in one snapshot. A member can have both an
        # explicit Telegram tag and a later commercial header. The header wins.
        with self._lock:
            rows = self._db.execute(
                """WITH candidates AS (
                       SELECT w.order_key, s.chat, s.title, s.version, s.mid,
                              count(*) OVER (PARTITION BY s.chat,s.mid) AS work_count
                       FROM work_ovn_originals w JOIN sp_ovn_evidence s USING(day,codes,starts,minutes)
                       WHERE w.day=:day
                       AND (s.total IS NULL OR w.total IS NULL OR s.total=w.total)
                       AND (s.mode IS NULL OR w.mode IS NULL OR s.mode=w.mode)
                       AND (s.venue IS NULL OR w.venue IS NULL OR s.venue=w.venue)
                       AND (s.sessions IS NULL OR w.sessions IS NULL OR s.sessions=w.sessions)
                       AND (s.price_split IS NULL OR w.price_split IS NULL OR s.price_split=w.price_split)
                   ), ranked AS (
                       SELECT *, row_number() OVER
                           (PARTITION BY order_key ORDER BY version DESC,mid DESC) AS rank
                       FROM candidates
                   ), matched AS (
                       SELECT order_key, max(CASE WHEN rank=1 THEN title END) AS title
                       FROM ranked GROUP BY order_key
                       HAVING count(DISTINCT chat)=1 AND max(work_count)=1
                   ), members AS (
                   SELECT 0 AS kind, o.order_key AS key, o.agent, t.origin AS origin,
                          o.service || coalesce((SELECT '；' || method || ' RM' || total_rm || ' ✅'
                              FROM ovn_payments WHERE order_key=o.order_key ORDER BY posted DESC,mid DESC LIMIT 1),'') AS service,
                          o.base_rm AS base, o.supplement_rm AS supplement, o.total_rm AS total,
                          b.id, b.code, b.starts, b.ends, b.state
                   FROM ovn_orders o JOIN ovn_order_members m USING(order_key)
                   JOIN bookings b ON b.id=m.booking_id
                   LEFT JOIN ovn_booking_tags t ON t.booking_id=b.id WHERE o.duty_day=:day
                   UNION ALL
                   SELECT 1, CAST(b.id AS TEXT), '', t.origin, 'OVN', b.amount, 0, b.amount,
                          b.id, b.code, b.starts, b.ends, b.state
                   FROM ovn_booking_tags t JOIN bookings b ON b.id=t.booking_id
                   WHERE t.duty_day=:day AND NOT EXISTS (
                       SELECT 1 FROM ovn_order_members m WHERE m.booking_id=b.id
                   )
                   UNION ALL
                   SELECT 2, p.order_key, p.agent, '', 'OVN', NULL, NULL, NULL,
                          b.id, b.code, b.starts, b.ends, b.state
                   FROM pending_ovn_pair_members p JOIN bookings b ON b.id=p.booking_id
                   WHERE p.duty_day=:day
                   UNION ALL
                   SELECT 3, printf('dispatch:%d:%d',o.chat,o.original), '未注明', '', o.service,
                          o.base,o.fee,o.base+o.fee,o.original,o.code,o.departed,o.closing,'sent'
                   FROM work_outcalls o
                   WHERE o.service IS NOT NULL AND o.booking_id IS NULL AND o.cancelled=0
                     AND date(o.posted,'unixepoch','+5 hours')=:day
                     AND o.departed+o.minutes*60>CAST(strftime('%s',:day||'T03:00:00+08:00','+1 day') AS INTEGER)
                   )
                   SELECT m.*, r.flags, s.title AS matched_title,
                      EXISTS (SELECT 1 FROM bookings b WHERE b.id=m.id AND m.kind<>3 AND b.state='sent'
                          AND (b.source_chat=b.target_chat OR b.target_message>0 OR EXISTS (
                              SELECT 1 FROM work_ovn_receipts w WHERE w.booking_id=b.id AND w.chat=b.target_chat)))
                          OR m.kind=3 AS room_posted
                   FROM members m
                   LEFT JOIN matched s ON s.order_key=m.key
                   LEFT JOIN duty_overnight r ON r.day=:day AND r.code=m.code
                   ORDER BY m.kind,m.key,m.id""", {"day": day.isoformat()}
            ).fetchall()
        ordered = []
        room_slots = set()
        for _, members in groupby(rows, itemgetter("kind", "key")):
            group_rows = list(members)
            active = [r for r in group_rows if r["state"] not in {"cancelled", "rejected"}]
            if not active:
                continue
            first = active[0]
            room_slots.update((r["code"],r["starts"]) for r in active if r["room_posted"])
            notes = []
            if first["kind"] == 3:
                notes.append("外出待签到")
            if len(active) != len(group_rows):
                notes.append("部分取消")
            if any(r["state"] != "sent" for r in active):
                notes.append("待核对送达")
            service = first["service"]
            if first["kind"] in (1, 2):
                minutes = (first["ends"] - first["starts"]) // 60
                service = f"OVN {minutes // 60}H" if minutes % 60 == 0 else f"OVN {minutes}min"
            agent = first["agent"]
            if first["kind"] != 1 and (not agent or agent == "未注明"):
                agent = first["origin"] or first["matched_title"] or agent
            order = OvernightOrder(min(r["starts"] for r in active), max(r["ends"] for r in active),
                                   agent, first["origin"] or "", tuple(r["code"] for r in active),
                                   service, *(Decimal(str(first[k])) if first[k] is not None else None
                                              for k in ("base", "supplement", "total")), "、".join(notes),
                                   code_flags=tuple(r["flags"] for r in active),
                                   member_slots=tuple((r["starts"],r["ends"]) for r in active))
            ordered.append((order.start, first["id"], order))
        # Include prebookings recorded only in the designated group. When the
        # work ledger already contains that worker and time, show its priced row once.
        with self._lock:
            refs = self._db.execute("""SELECT s.*,d.body,d.source,h.booking_id AS resolved_booking,
                (SELECT flags FROM duty_overnight o WHERE o.day=s.day AND o.code=s.code) AS flags
                FROM active_ovn_references s LEFT JOIN ovn_hold_resolutions h USING(chat,mid,code,day)
                LEFT JOIN ovn_reference_details d USING(chat,mid) WHERE s.day=? AND (h.mid IS NULL OR h.booking_id IS NOT NULL)
                ORDER BY s.chat,s.mid,s.code""",(day.isoformat(),)).fetchall()
        reference_slots = {(r["code"], r["starts"]) for r in refs if r["resolved_booking"] is None}
        for idx,(stamp,ident,order) in enumerate(ordered):
            missing = [code for code,(start,_) in zip(order.codes,order.member_slots)
                       if (code,start) in reference_slots and (code,start) not in room_slots]
            if missing:
                note = "预订群⚠️ · " + "+".join(missing) + " 编号群未出单"
                ordered[idx] = (stamp,ident,replace(order,status="、".join(filter(None,(order.status,note)))))
        # A forwarded original can identify the source of an otherwise unnamed room order.
        for idx,(stamp,ident,order) in enumerate(ordered):
            if order.agent not in ("","未注明") or len(order.codes)!=1 or len(order.member_slots)!=1:
                continue
            begin,end=order.member_slots[0]
            sources={r["source"] for r in refs if r["source"] and r["code"]==order.codes[0] and
                     r["starts"]==begin and r["minutes"]==(end-begin)//60}
            if len(sources)==1:
                ordered[idx]=(stamp,ident,replace(order,agent=sources.pop()))
        occupied = {(code,stamp) for _,_,order in ordered for code,(stamp,_) in zip(order.codes,order.member_slots)}
        for _, group_rows in groupby(refs, itemgetter("chat","mid")):
            members = [r for r in group_rows if r["resolved_booking"] is None and (r["code"],r["starts"]) not in occupied]
            if not members:
                continue
            first = members[0]
            codes = tuple(r["code"] for r in members)
            body = first["body"] or ""
            prices = dict(re.findall(r"^\s*(\d{3}|MM)\s+(?:6|8|10|12|24)\s*(?:hours?|hrs?|h)\s+(?:RM\s*)?(\d+)\s*$",body,_FLAGS|re.M))
            total_field = re.search(r"^\s*(?:Total|合计|总计)\s*[:：]?\s*(?:RM\s*)?(\d+(?:\.\d{1,2})?)\s*$",body,_FLAGS|re.M)
            fee_field = re.search(r"^\s*(?:Driver|车费|車費)\s*[-:：]?\s*(?:RM\s*)?(\d+)\s*$",body,_FLAGS|re.M)
            complete = not prices or set(codes)==set(prices)
            fee = Decimal(fee_field[1]) if fee_field and complete else None
            total = Decimal(total_field[1]) if total_field and complete else None
            base = total-fee if total is not None and fee is not None else None
            if total is None and prices and all(code in prices for code in codes):
                base = sum(Decimal(prices[c]) for c in codes)
                total = base+(fee or 0)
            detail = next((m for line in body.splitlines() if (m := _CLOCK_PRICE_OVN.fullmatch(line.strip()))),None)
            if total is None and detail and len(codes)==1 and detail["code"].upper()==codes[0]:
                base,fee = Decimal(detail["base"]),Decimal(detail["fee"])
                total = base+fee
            if total is None:
                stated = re.findall(r"^\s*(?:RM\s*(\d+)|(\d+)\s*RM)\s*$",body,_FLAGS|re.M)
                if len(stated)==1:
                    total=Decimal(stated[0][0] or stated[0][1])
            if total is None:
                compact = re.search(r"\b(?:overnight|ovn)\s+(?:RM\s*)?(\d+)\s*$",body,_FLAGS)
                if compact:
                    total = Decimal(compact[1])
            # A shared date does not imply a start time or an eight-hour duration.
            slots = tuple((r["starts"], r["starts"]+r["minutes"]*60 if r["starts"] is not None and r["minutes"] else None)
                          for r in members)
            labels = []
            for code,(begin,end) in zip(codes,slots):
                label = "时间待补" if begin is None else _slot_time(datetime.fromtimestamp(begin,MYT),day)
                if end is not None:
                    label = _slot_range(datetime.fromtimestamp(begin,MYT),datetime.fromtimestamp(end,MYT),day)
                labels.append(label)
            slot_label = labels[0] if len(set(labels))==1 else " / ".join(f"{c} {v}" for c,v in zip(codes,labels))
            stamp = min((begin for begin,_ in slots if begin is not None),default=_timestamp(datetime.combine(day,time(11),MYT)))
            venue = next((line.strip() for line in body.splitlines() if re.search(r"\bhotel\b|酒店|^送\s+\S",line,_FLAGS) and len(line)<120),"")
            terms={r["minutes"] for r in members}
            term = next(iter(terms)) if len(terms)==1 else None
            sessions = re.search(r"(?:小时|小時|hrs?|hours?|h)\s*(\d+)\s*(?:次|shots?|s)\b",body,_FLAGS)
            if not sessions:
                sessions = re.search(r"(?:小时|小時)\s*(\d+)\s*次",body)
            service = ("Incall " if re.search(r"incall|\bic\b",body,_FLAGS) else "")+"OVN"
            if term:
                service += f" {term//60}H" if term%60==0 else f" {term}min"
                if sessions:
                    service += sessions[1]+"S"
            if venue:
                service += " · "+venue
            order = OvernightOrder(stamp,stamp,first["source"] or "预订群","",codes,service,base,fee,total,"预订群⚠️ · 编号群未出单",
                                   code_flags=tuple(r["flags"] for r in members),slot_label=slot_label)
            ordered.append((stamp,first["mid"],order))
        with self._lock:
            pending = self._db.execute("""SELECT d.*,o.flags FROM room_dispatches d JOIN routes r
                ON r.code=d.code AND r.target=d.chat LEFT JOIN duty_overnight o ON o.day=d.day AND o.code=d.code
                WHERE d.day=? AND d.closed=0 AND d.booking_id IS NULL
                AND json_extract(d.fields,'$.collection') IS NOT NULL""", (day.isoformat(),)).fetchall()
        for row in pending:
            fields = json.loads(row["fields"])
            base, fee = Decimal(fields["price"]), Decimal(fields["fee"])
            order = OvernightOrder(row["posted"], row["posted"], fields.get("agent","编号群"), "",
                (row["code"],), _dispatch_service(fields), base, fee, base+fee, "待签到",
                code_flags=(row["flags"],), slot_label=_PAID_OVN_WAIT)
            ordered.append((row["posted"],row["mid"],order))
        return [order for _, _, order in sorted(ordered, key=itemgetter(0, 1))]

    def settle_overnight_holds(self, now):
        """Hand a prebooking to its room order, or expire just its provisional hold at 6pm MYT."""
        local = now.astimezone(_LEDGER_MYT)
        day = duty_day(local)
        last_due = day if local >= datetime.combine(day, time(18), _LEDGER_MYT) else day-timedelta(days=1)
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO ovn_hold_policy VALUES(1,?)", (day.isoformat(),))
            db.execute(f"""INSERT OR IGNORE INTO ovn_hold_resolutions
                SELECT s.chat,s.mid,s.code,s.day,min(b.id),:now
                FROM pending_ovn_references s JOIN bookings b ON b.code=s.code
                JOIN routes r ON r.code=b.code AND r.target=b.target_chat
                WHERE s.day>=(SELECT first_day FROM ovn_hold_policy)
                  AND b.state='sent' AND {IS_OVERNIGHT_BOOKING}
                  AND (b.source_chat=b.target_chat OR b.target_message>0 OR EXISTS (
                    SELECT 1 FROM work_ovn_receipts w WHERE w.chat=b.target_chat AND w.booking_id=b.id))
                  AND date(b.starts,'unixepoch','+5 hours')=s.day
                  AND (b.starts=s.starts OR (s.starts IS NULL AND NOT EXISTS (
                      SELECT 1 FROM active_ovn_references x WHERE x.code=s.code AND x.day=s.day
                      AND (x.chat,x.mid)!=(s.chat,s.mid))))
                GROUP BY s.chat,s.mid,s.code,s.day HAVING count(*)=1""", {"now":_timestamp(now)})
            db.execute("""INSERT OR IGNORE INTO ovn_hold_resolutions
                SELECT chat,mid,code,day,NULL,? FROM pending_ovn_references
                WHERE day BETWEEN (SELECT first_day FROM ovn_hold_policy) AND ?""",
                       (_timestamp(now),last_due.isoformat()))

    def bind_overnight_reference_group(self, chat):
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO ovn_reference_groups VALUES (?)", (chat,))

    @staticmethod
    def _reference_targets(db, chat, mid):
        return db.execute("""SELECT s.* FROM ovn_reference_slots s WHERE s.chat=? AND
            (s.mid=? OR EXISTS (SELECT 1 FROM ovn_reference_updates u WHERE u.chat=s.chat
             AND u.mid=? AND u.original=s.mid AND u.code=s.code AND u.day=s.day))""",
            (chat, mid, mid)).fetchall()

    def _review_overnight(self, db, message, rows, day_text, reply_mid, prior, username, source):
        chat, mid = message["chat"]["id"], message["message_id"]
        topic = source_topic(message) or 0
        version = message.get("edit_date") or message["date"]
        reply = message.get("reply_to_message") or {}
        command = re.fullmatch(r"(new|cc)(?:\s+(\d{3}|MM))?", day_text, _FLAGS)
        if command and reply_mid and source_topic(message) == source_topic(reply):
            target = reply_mid
            marker = re.search(r"^OVN #(\d+) ", reply.get("text") or "")
            author = reply.get("from") or {}
            if marker and author.get("is_bot") and username and author.get("username","").lower() == username:
                target = int(marker[1])
            case = db.execute("SELECT * FROM ovn_decisions WHERE chat=? AND mid=? AND topic=?",
                              (chat,target,topic)).fetchone()
            if case and not (case["state"]=="new" and not marker and command[1].lower()=="cc"):
                if marker and author.get("is_bot") and username and author.get("username","").lower() == username:
                    stamp = re.search(r"^OVN #\d+ v(\d+) ", reply.get("text") or "")
                    if not stamp or int(stamp[1]) != case["revision"]:
                        return mid, "This request was edited. Reply to the latest prompt. 预约已编辑，请回复最新的确认提示。"
                if case["state"] != "pending" or not _direct_worker_author(message):
                    return (mid, "")
                # Explicitly verified earlier copies of an original are retired
                # only after a decision, within the same transaction as its result.
                copies = [list(r) for r in db.execute("""SELECT old_mid,code,day,starts,minutes
                    FROM ovn_review_prior_versions WHERE chat=? AND mid=?""",(chat,target))]
                prior_slots = json.loads(case["old_slots"])
                for old in prior_slots if copies else ():
                    current = db.execute("""SELECT mid,code,day,starts,minutes FROM ovn_reference_slots
                        WHERE chat=? AND mid=? AND code=?""",(chat,old[0],old[1])).fetchone()
                    if not current or list(current)!=old or any(r not in prior_slots for r in copies):
                        return mid, "Original changed. Please check the latest booking. 原单已变更，请核对最新预约。"
                if command[1].lower() == "cc":
                    for old_mid, code, day, _, _ in copies:
                        db.execute("DELETE FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=? AND day=?",
                                   (chat,old_mid,code,day))
                    db.execute("UPDATE ovn_decisions SET state='cc' WHERE chat=? AND mid=?", (chat,target))
                    return mid, "Cc · Latest request discarded. Original kept. 最新预约已撤销，保留原单。"
                proposed = json.loads(case["proposed"])
                previous = prior_slots
                corrected = command[2] and command[2].upper()
                if corrected and len(proposed) != 1:
                    return mid, "Please specify one worker per change. 请逐个编号更改。"
                for slot in proposed:
                    if corrected:
                        slot[0] = corrected
                    code, day, start, minutes = slot
                    if not self.get_route(code) or self.overnight_roster_status(date.fromisoformat(day)).get(code) == "out":
                        return mid, f"{code} unavailable or unregistered. Reply to the request with New + correct code, or Cc. 编号未绑定或已 OUT。请回复原消息 New 加正确编号，或 Cc。"
                    if start and minutes and not any(old[1]==code and old[3]==start and old[4]==minutes for old in previous):
                        clash = db.execute(f"SELECT 1 FROM bookings WHERE code=? AND starts<? AND ends>? AND state IN {OCCUPIED} LIMIT 1",
                                           (code,start+minutes*60,start)).fetchone()
                        if clash:
                            return mid, f"{code} has another booking at that time. Original kept. 该时段已有其他预约，保留原单。"
                # Check the exact records seen when asking. A later decision must
                # never overwrite a booking that changed while this reply was pending.
                existing = self._review_matches(db, chat, proposed)
                for old in previous:
                    current = db.execute("SELECT mid,code,day,starts,minutes FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=?",
                                         (chat,old[0],old[1])).fetchone()
                    if not current or list(current) != old:
                        return mid, "The original changed. Please repost the latest request. 原单已变更，请重发最新预约。"
                if any(list(r) not in previous and any(n[0]==r["code"] for n in proposed) for r in existing) or len(previous)-len(copies) > len(proposed):
                    return mid, "Several bookings match. Reply Cc here, then reply to the intended original with the updated booking. 有多张可能的原单，请先回复 Cc，再对要更改的原单回复完整预约。"
                for old_mid, code, day, _, _ in previous:
                    db.execute("DELETE FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=? AND day=?",
                               (chat,old_mid,code,day))
                db.execute("INSERT OR REPLACE INTO ovn_reference_messages VALUES(?,?,?,0)",(chat,target,case["revision"]))
                for code, day, start, minutes in proposed:
                    db.execute("INSERT OR REPLACE INTO ovn_reference_slots VALUES(?,?,?,?,?,?)",
                               (chat,target,code,day,start,minutes))
                db.execute("INSERT OR REPLACE INTO ovn_reference_details VALUES(?,?,?,?)",
                           (chat,target,case["body"],case["source"]))
                db.execute("UPDATE ovn_decisions SET state='new' WHERE chat=? AND mid=?",(chat,target))
                return mid, "New · Latest booking confirmed. 已采用最新预约：" + ", ".join(r[0] for r in proposed)
        known = db.execute("SELECT * FROM ovn_decisions WHERE chat=? AND mid=?", (chat,mid)).fetchone()
        if known and (known["revision"] >= version or known["state"] == "cc"):
            return mid, ""
        if not rows:
            if known and known["state"] == "pending":
                db.execute("UPDATE ovn_decisions SET state='cc',revision=? WHERE chat=? AND mid=?",(version,chat,mid))
                return mid, "Pending change withdrawn. Original kept. 待确认更改已撤回，保留原单。"
            return None
        proposed = [[code,day.isoformat(),start,minutes] for code,day,start,minutes in rows]
        matches = self._review_matches(db,chat,proposed)
        anchored = self._reference_targets(db,chat,reply_mid) if reply_mid else []
        own = self._reference_targets(db,chat,mid) if prior else []
        if anchored or own:
            anchor_ids = {(r["mid"],r["code"]) for r in (*anchored,*own)}
            scoped = [r for r in matches if (r["mid"],r["code"]) in anchor_ids]
            if scoped:
                matches = scoped
            # Explicitly linked same-code details and ordinary edits retain the
            # existing fill-in workflow. A changed worker still needs a decision.
            if own and matches and all(any(r["code"]==n[0] and (r["mid"],r["code"]) in anchor_ids
                                   for n in proposed) for r in matches):
                return None
        if own and not matches and len(own)==len(proposed)==1 and own[0]["code"]!=proposed[0][0]:
            matches = [db.execute("SELECT mid,code,day,starts,minutes FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=?",
                                  (chat,own[0]["mid"],own[0]["code"])).fetchone()]
        if known and known["state"]=="pending" and not matches:
            matches = [dict(zip(("mid","code","day","starts","minutes"),r)) for r in json.loads(known["old_slots"])]
        if not matches and all(self.get_route(n[0]) for n in proposed) and not known:
            return None
        # Supplying a missing time for a single confirmed slot is unambiguous.
        if len(proposed)==len(matches)==1 and matches[0]["code"]==proposed[0][0] and matches[0]["starts"] is None and proposed[0][2] is not None:
            return None
        db.execute("INSERT OR REPLACE INTO ovn_decisions VALUES(?,?,?,?,?,?, 'pending',?,?)",
                   (chat,mid,topic,version,json.dumps([[r[k] for k in ("mid","code","day","starts","minutes")] for r in matches]),json.dumps(proposed),day_text,source))
        old = ", ".join(dict.fromkeys(r["code"] for r in matches)) or "?"
        new = ", ".join(n[0] for n in proposed)
        return mid, (f"OVN #{mid} v{version} · {rows[0][1]:%d/%m} · {old} → {new}\n"
                     "Possible duplicate or wrong code. Reply New to use the latest booking, or Cc to keep the original. For a typo, reply New + correct code.\n"
                     "疑似重复预约或编号写错。回复 New 用最新单，Cc 保留原单。编号写错请回复 New 加正确编号。")

    @staticmethod
    def _review_matches(db, chat, proposed):
        matches = {}
        for code, day, start, minutes in proposed:
            for row in db.execute("SELECT mid,code,day,starts,minutes FROM ovn_reference_slots WHERE chat=? AND day=?",
                                  (chat,day)):
                exact = row["code"] == code
                similar = (code.isdigit() and row["code"].isdigit() and len(code)==len(row["code"])
                           and (sorted(code)==sorted(row["code"]) or sum(a!=b for a,b in zip(code,row["code"]))==1))
                a, length = row["starts"], row["minutes"]
                if exact and a is not None and start is not None and length and minutes:
                    exact = a < start+minutes*60 and start < a+length*60
                if exact or (similar and a is not None and a==start and minutes and minutes==length):
                    matches[row["mid"],row["code"]] = row
        return list(matches.values())

    def observe_overnight_reference(self, message, *, edited=False, username=None):
        chat = message["chat"]["id"]
        with self._lock:
            if not self._db.execute("SELECT 1 FROM ovn_reference_groups WHERE chat=?", (chat,)).fetchone():
                return
        pinned = message.get("pinned_message")
        if pinned and pinned.get("chat", {}).get("id") == chat:
            message = pinned
        if message.get("from", {}).get("is_bot") or not message.get("date"):
            return
        text = (message.get("text") or message.get("caption") or "").strip()
        mid = message["message_id"]
        revision = message.get("edit_date") or message["date"]
        named_cc = re.fullmatch(r"(?:cc\s+(\d{3}|MM)|(\d{3}|MM)\s+cc)", text, _FLAGS)
        cancelled = bool(named_cc) or text.casefold() in {"cc", "cancel", "cancelled", "取消"}
        reply = message.get("reply_to_message") or {}
        reply_mid = reply.get("message_id") if reply.get("chat", {}).get("id") == chat else None
        posted = datetime.fromtimestamp((message.get("forward_origin") or {}).get("date")
                                        or message.get("forward_date") or message["date"], MYT)
        rows = [] if cancelled else _dated_reference_rows(text, posted)
        events = [] if cancelled else _dated_roster_events(text, posted)
        text = _reference_clock_text(text)
        detail_text = re.sub(rf"^({_OVN_DATE})\s+(\d{{3}}|MM)\s+", r"\2 \1 ", text, flags=_FLAGS)
        detail = _REFERENCE_DETAIL.fullmatch(detail_text)
        confirmed = _REFERENCE_CONFIRM_REPLY.fullmatch(text)
        extra = re.fullmatch(r"\+\s*(?:多一个|多一個|再加)?\s*(\d{3}|MM)", text, _FLAGS)
        if not (rows or events or cancelled or detail or (reply_mid and (confirmed or extra or re.fullmatch(r"new(?:\s+(?:\d{3}|MM))?", text, _FLAGS)))
                or edited or message.get("edit_date")):
            return
        with self._write() as db:
            targets = self._reference_targets(db, chat, reply_mid) if reply_mid else []
            prior = db.execute("SELECT version,cancelled FROM ovn_reference_messages WHERE chat=? AND mid=?",
                               (chat, mid)).fetchone()
            if prior and (prior["cancelled"] or prior["version"] >= revision and not (edited and prior["version"]==revision)):
                return
            origin = message.get("forward_origin") or {}
            source = ((origin.get("sender_user") or message.get("forward_from") or {}).get("first_name")
                      or origin.get("sender_user_name") or message.get("forward_sender_name")
                      or (message.get("from") or {}).get("first_name") or "")
            decision = self._review_overnight(db,message,rows,text,reply_mid,prior,username,source)
            if rows and not decision:
                db.execute("INSERT OR REPLACE INTO ovn_reference_details VALUES(?,?,?,?)",(chat,mid,text,source))
            if decision:
                return decision
            if (named_cc or (cancelled and not reply_mid and not prior and not edited
                             and not message.get("edit_date"))):
                if not _direct_worker_author(message, allow_quote=True):
                    return
                code = (named_cc[1] or named_cc[2]).upper() if named_cc else None
                slots = db.execute("""SELECT s.* FROM pending_ovn_references s
                    LEFT JOIN ovn_reference_topics t USING(chat,mid)
                    WHERE s.chat=? AND coalesce(t.topic,0)=? AND s.day>=?
                    AND (? IS NULL OR s.code=?)""",
                    (chat,source_topic(message) or 0,duty_day(posted).isoformat(),code,code)).fetchall()
                if reply_mid:
                    anchors = {(r["mid"],r["code"],r["day"]) for r in targets}
                    slots = [r for r in slots if (r["mid"],r["code"],r["day"]) in anchors]
                # Remember even an ambiguous command so replay cannot cancel a later booking.
                db.execute("INSERT OR REPLACE INTO ovn_reference_messages VALUES(?,?,?,1)",(chat,mid,revision))
                if len(slots) == 1:
                    r = slots[0]
                    db.execute("INSERT OR IGNORE INTO ovn_hold_resolutions VALUES(?,?,?,?,NULL,?)",
                               (chat,r["mid"],r["code"],r["day"],revision))
                elif slots:
                    return mid, "Please reply cc to the original overnight booking."
                return
            if cancelled and reply_mid:
                mid = reply_mid
                prior = db.execute("SELECT version,cancelled FROM ovn_reference_messages WHERE chat=? AND mid=?",
                                   (chat, mid)).fetchone()
                if prior and (prior["cancelled"] or prior["version"] > revision):
                    return
            if cancelled and reply_mid:
                if targets and all(r["mid"] != reply_mid for r in targets):
                    for r in targets:
                        db.execute("DELETE FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=? AND day=?",
                                   (chat, r["mid"], r["code"], r["day"]))
            own = self._reference_targets(db, chat, mid)
            # A confirmation in reply to a dated availability question establishes the
            # original message as the booking. A later reply to either message can fill it.
            if confirmed and reply_mid and not targets and reply.get("date") and not reply.get("from", {}).get("is_bot"):
                question = _OVN_QUESTION.fullmatch((reply.get("text") or reply.get("caption") or "").strip())
                if question and not db.execute("SELECT 1 FROM ovn_reference_messages WHERE chat=? AND mid=?",
                                               (chat, reply_mid)).fetchone():
                    question_date = datetime.fromtimestamp(reply["date"], MYT)
                    candidate = _dated_reference_rows(f"{question['code']} {question['day']} OVN", question_date)
                    if candidate:
                        code, day, _, _ = candidate[0]
                        if self.get_route(code) and self.overnight_roster_status(day).get(code) != "out":
                            db.execute("INSERT INTO ovn_reference_messages VALUES(?,?,?,0)",
                                       (chat, reply_mid, reply["date"]))
                            db.execute("INSERT INTO ovn_reference_slots VALUES(?,?,?,?,NULL,NULL)",
                                       (chat, reply_mid, code, day.isoformat()))
                            targets = self._reference_targets(db, chat, reply_mid)
            if extra and len(targets) == 1:
                target = targets[0]
                rows = [(extra[1].upper(), date.fromisoformat(target["day"]), target["starts"], target["minutes"])]
            elif extra and reply_mid and reply.get("date") and not db.execute(
                    "SELECT 1 FROM ovn_reference_messages WHERE chat=? AND mid=?", (chat, reply_mid)).fetchone():
                anchor = _dated_reference_rows(reply.get("text") or "", datetime.fromtimestamp(reply["date"], MYT))
                if len(anchor) == 1:
                    rows = [(extra[1].upper(), *anchor[0][1:])]
            if not rows and (detail or confirmed):
                context = targets or own
                if detail and detail["code"]:
                    context = [r for r in context if r["code"] == detail["code"].upper()]
                if detail and detail["code"] and not detail["day"] and not context and not reply_mid:
                    candidates = db.execute("SELECT * FROM ovn_reference_slots WHERE chat=? AND code=? AND day>=?",
                                            (chat, detail["code"].upper(), duty_day(posted).isoformat())).fetchall()
                    if len(candidates) == 1 and candidates[0]["starts"] is None:
                        targets = context = candidates
                if detail and detail["day"]:
                    try:
                        day_key = _reference_day(detail["day"], duty_day(posted)).isoformat()
                    except (ValueError, OverflowError):
                        return
                    if not context and not reply_mid and detail["code"]:
                        context = db.execute("SELECT * FROM ovn_reference_slots WHERE chat=? AND code=? AND day=?",
                                             (chat, detail["code"].upper(), day_key)).fetchall()
                        if len(context) == 1:
                            targets = context
                    context = [r for r in context if r["day"] == day_key]
                if len(context) == 1:
                    r = context[0]
                    day = date.fromisoformat(r["day"])
                    clock = detail["clock"] if detail else confirmed["clock"]
                    suffix = (clock or "") + (" " + detail["term"] if detail and detail["term"] else "")
                    rows = _dated_reference_rows(f"{r['code']} {day:%d/%m/%Y} OVN {suffix}", posted)
            if not (rows or events or cancelled or (prior and (edited or message.get("edit_date")))):
                return
            db.execute("INSERT OR REPLACE INTO ovn_reference_messages VALUES(?,?,?,?)",
                       (chat, mid, revision, int(cancelled)))
            keep = set()
            for code, day, starts, minutes in rows:
                if not self.get_route(code) or self.overnight_roster_status(day).get(code) == "out":
                    continue
                day_key = day.isoformat()
                matches = [r for r in (*own, *targets) if r["code"] == code and r["day"] == day_key]
                original = matches[0]["mid"] if matches else mid
                attach_to_existing = extra or (not reply_mid and
                    (starts is not None or re.search(_REFERENCE_CONFIRMED, text, _FLAGS)))
                if not matches and not prior and attach_to_existing:
                    pending = db.execute("SELECT mid,starts FROM ovn_reference_slots WHERE chat=? AND code=? AND day=?",
                                         (chat, code, day_key)).fetchall()
                    if len(pending) == 1 and (pending[0]["starts"] in (None, starts) or starts is None):
                        original = pending[0]["mid"]
                if original == mid or reply_mid == original:
                    db.execute("INSERT OR IGNORE INTO ovn_reference_topics VALUES(?,?,?)",
                               (chat,original,source_topic(message) or 0))
                if original == mid:
                    keep.add(code)
                latest = db.execute("""SELECT max(version) FROM (
                    SELECT version FROM ovn_reference_updates WHERE chat=? AND original=? AND code=? AND day=?
                    UNION ALL SELECT version FROM ovn_reference_messages WHERE chat=? AND mid=?)""",
                    (chat, original, code, day_key, chat, original)).fetchone()[0]
                if latest is None or latest <= revision:
                    db.execute("""INSERT INTO ovn_reference_slots VALUES(?,?,?,?,?,?)
                        ON CONFLICT(chat,mid,code) DO UPDATE SET day=excluded.day,
                        starts=coalesce(excluded.starts,CASE WHEN day=excluded.day THEN starts END),
                        minutes=coalesce(excluded.minutes,CASE WHEN day=excluded.day THEN minutes END)""",
                        (chat, original, code, day_key, starts, minutes))
                if original != mid:
                    db.execute("INSERT OR REPLACE INTO ovn_reference_updates VALUES(?,?,?,?,?,?)",
                               (chat, mid, code, original, day_key, revision))
            for r in own:
                if r["mid"] == mid and r["code"] not in keep:
                    db.execute("DELETE FROM ovn_reference_slots WHERE chat=? AND mid=? AND code=?", (chat, mid, r["code"]))
            db.execute("DELETE FROM ovn_roster_events WHERE chat=? AND mid=?", (chat, mid))
            db.executemany("INSERT OR REPLACE INTO ovn_roster_events VALUES(?,?,?,?,?)",
                           [(chat, mid, code, day.isoformat(), status) for code, day, status in events])

    def overnight_roster_status(self, day):
        with self._lock:
            rows = self._db.execute("""SELECT e.code,e.status FROM ovn_roster_events e
                JOIN ovn_reference_groups USING(chat) JOIN ovn_reference_messages m USING(chat,mid)
                WHERE e.day<=? ORDER BY e.day,m.version,e.mid""", (day.isoformat(),)).fetchall()
            return dict(rows)

    def overnight_reference_slots(self, code, day):
        with self._lock:
            return self._db.execute("""SELECT DISTINCT starts,minutes FROM pending_ovn_references WHERE code=? AND day=? ORDER BY starts""",
                (code, day.isoformat())).fetchall()

    def overnight_slots_for_code(self, code, day):
        opening = datetime.combine(day, time(3), MYT)
        with self._lock:
            return self._db.execute(f"""SELECT b.starts,b.ends,b.state FROM bookings b WHERE b.code=?
                AND b.starts>=? AND b.starts<? AND b.state IN {OCCUPIED} AND {IS_OVERNIGHT_BOOKING}
                ORDER BY b.starts,b.id""", (code,_timestamp(opening),_timestamp(opening+timedelta(days=1)))).fetchall()

    def overnight_codes(self, instant: datetime) -> list[tuple[str, str]] | None:
        """Find staff with an eight-hour gap starting before their shift closes."""
        rows = self.overnight_starts(instant)
        return None if rows is None else [(code, flags) for code, flags, _ in rows]

    def overnight_starts(self, instant: datetime, *, roster_day=None, references=False) -> list[tuple[str, str, int]] | None:
        """Return each eligible worker's earliest full eight-hour start as a Unix timestamp."""
        day = duty_day(instant)
        hotel_open = datetime.combine(day, time(11), _LEDGER_MYT)
        hotel_close = datetime.combine(day + timedelta(days=1), time(3), _LEDGER_MYT)
        roster_day = roster_day or day
        shift = (day-roster_day).days * 86400
        first = max(_timestamp(hotel_open), _timestamp(instant.replace(second=0, microsecond=0)))
        duration = 8 * 3600
        with self._lock:
            rows = self._db.execute(
                f"""WITH roster AS (
                        SELECT m.code, o.flags, o.eligible, max(min(o.opens+?,coalesce(a.opens,o.opens+?)),?) AS first,
                               min(o.closes+?,?) AS closing, s.ended_at
                        FROM duty_members m LEFT JOIN duty_overnight o USING (day,code)
                        LEFT JOIN effective_shift_ends s ON s.day=? AND s.code=m.code
                        LEFT JOIN room_shift_starts a ON a.day=? AND a.code=m.code
                        WHERE m.day=? AND (s.ended_at IS NULL OR s.ended_at>=?)
                        AND NOT EXISTS (
                            SELECT 1 FROM bookings b WHERE b.code=m.code AND b.state='sent'
                            AND b.starts>=? AND b.starts<? AND b.ends>? AND {IS_OVERNIGHT_BOOKING}
                        )
                    ), busy AS (
                        SELECT b.code,CASE WHEN {IS_OVERNIGHT_BOOKING} THEN b.starts-{OVERNIGHT_LEAD_SECONDS}
                                           ELSE b.starts END AS starts,b.ends FROM bookings b JOIN roster r USING (code)
                        WHERE b.state IN {OCCUPIED} AND b.ends>r.first AND b.starts<r.closing+?+{OVERNIGHT_LEAD_SECONDS}
                        UNION ALL
                        SELECT p.code,p.starts,p.ends FROM availability_blocks p JOIN roster r USING (code)
                        WHERE p.ends>r.first AND p.starts<r.closing+?
                        UNION ALL
                        SELECT v.code,v.starts,v.starts+v.minutes*60 FROM pending_ovn_references v
                        JOIN roster r ON r.code=v.code
                        WHERE ? AND v.starts+v.minutes*60>r.first AND v.starts<r.closing+?
                    )
                    SELECT NULL AS code, NULL AS flags, NULL AS first, NULL AS closing, NULL AS ended_at,
                           NULL AS starts, NULL AS ends
                    WHERE NOT EXISTS (SELECT 1 FROM duty_days WHERE day=?)
                       OR EXISTS (SELECT 1 FROM roster WHERE flags IS NULL)
                    UNION ALL
                    SELECT r.code, r.flags, r.first, r.closing, r.ended_at, b.starts, b.ends
                    FROM roster r LEFT JOIN busy b ON b.code=r.code
                    WHERE r.eligible=1 AND r.first<r.closing
                    ORDER BY code, starts""",
                (shift, shift, first, shift, _timestamp(hotel_close), day.isoformat(), day.isoformat(), roster_day.isoformat(), first + duration,
                 _timestamp(hotel_close-timedelta(days=1)), _timestamp(hotel_close), first,
                 duration, duration, int(references), duration, roster_day.isoformat()),
            ).fetchall()
        if rows and rows[0]["code"] is None:
            return None
        available = []
        for (code, flags, start, closing, ended_at), bookings in groupby(
                rows, itemgetter("code", "flags", "first", "closing", "ended_at")):
            for entry in bookings:
                if entry["starts"] is None or start + duration <= entry["starts"]:
                    break
                # The next candidate is the first whole minute at or after checkout.
                start = max(start, (entry["ends"] + 59) // 60 * 60)
                if start >= closing:
                    break
            if start < closing and (ended_at is None or start + duration <= ended_at):
                available.append((code, flags, start))
        return available

    def claim(self, booking_id):
        # Commit before the network request. Redelivery must never send again
        # after this transition, including a crash before recording success.
        with self._write() as db:
            return db.execute(
                "UPDATE bookings SET state='sending' WHERE id=? AND state='held'",
                (booking_id,),
            ).rowcount == 1

    def mark_sent(self, booking_id, target_message):
        with self._write() as db:
            changed = db.execute(
                "UPDATE bookings SET state='sent', target_message=? "
                "WHERE id=? AND state IN ('sending','uncertain')",
                (target_message, booking_id),
            ).rowcount == 1
            if not changed and target_message is not None:
                # A worker may already have confirmed or cancelled the order while sendMessage was in flight.
                # Keep the genuine dispatch message anchor; the worker original remains in its own receipt.
                db.execute(
                    """UPDATE bookings SET target_message=? WHERE id=? AND source_chat!=target_chat
                       AND state IN ('sent','cancelled') AND (target_message IS NULL OR EXISTS (
                           SELECT 1 FROM work_ovn_receipts r WHERE r.chat=bookings.target_chat
                           AND r.message_id=bookings.target_message AND r.booking_id=bookings.id))""",
                    (target_message, booking_id),
                )
            return changed

    def mark_uncertain(self, booking_id):
        with self._write() as db:
            return db.execute(
                "UPDATE bookings SET state='uncertain' WHERE id=? AND state='sending'",
                (booking_id,),
            ).rowcount == 1

    def mark_rejected(self, booking_id):
        with self._write() as db:
            return db.execute(
                "UPDATE bookings SET state='rejected' WHERE id=? AND state='sending'",
                (booking_id,),
            ).rowcount == 1

    def _work_reply_candidates(self, db, chat, mid, *, include_retimes=False):
        return db.execute(
            f"""SELECT b.*, {IS_OVERNIGHT_BOOKING} AS overnight FROM bookings b WHERE b.id IN (
                SELECT id FROM bookings WHERE target_chat=:chat AND target_message=:mid
                UNION SELECT id FROM bookings WHERE source_chat=:chat AND source_message=:mid AND target_chat=:chat
                UNION SELECT booking_id FROM work_ovn_receipts WHERE chat=:chat AND message_id=:mid
                UNION SELECT booking_id FROM booking_waits WHERE chat=:chat AND :mid IN (mid,prompt_mid)
                UNION SELECT booking_id FROM work_retime_events WHERE :include_retimes AND chat=:chat AND message_id=:mid AND applied=1
            ) LIMIT 2""", {"chat": chat, "mid": mid, "include_retimes": include_retimes}).fetchall()

    def _routed_work_reply(self, rows, chat):
        if len(rows) == 1 and rows[0]["target_chat"] == chat and self.get_route(rows[0]["code"]) == chat:
            return rows[0]

    def _restore_room_arrival(self, db, row, message, target):
        """A new desk R after an explicit room cancellation starts a fresh check-in window."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        body = message.get("text", "").strip()
        if body.casefold() != "r":
            raw = message.get("text", "").encode("utf-16-le")
            tags = [tag for tag in message.get("entities", ()) if tag.get("type") in ("mention", "text_mention")]
            for tag in sorted(tags, key=itemgetter("offset"), reverse=True):
                offset = 2 * tag["offset"]
                raw = raw[:offset] + raw[offset + 2 * tag["length"]:]
            if raw.decode("utf-16-le").strip().casefold() != "r":
                return False
        bid = row["id"]
        day = duty_day(datetime.fromtimestamp(posted, MYT))
        if (duty_day(datetime.fromtimestamp(row["starts"], MYT)) != day
                or target.get("edit_date")):
            return False
        # cc_trials retains the quoted booking for cancellations recorded by older releases.
        last = db.execute("""SELECT mid,action FROM (
                SELECT mid,action FROM room_rebook_events WHERE booking_id=?
                UNION ALL SELECT t.mid,'cancel' FROM cc_trials t JOIN work_cancel_events c
                    ON c.chat=t.chat AND c.message_id=t.mid WHERE t.chat=? AND t.quoted=?
            ) ORDER BY mid DESC LIMIT 1""", (bid,chat,bid)).fetchone()
        if not last or last["action"] != "cancel" or mid <= last["mid"]:
            return False
        if db.execute("""SELECT 1 FROM ordinary_visits WHERE booking_id=?
                UNION ALL SELECT 1 FROM booking_attendance WHERE booking_id=?
                UNION ALL SELECT 1 FROM work_outcalls WHERE booking_id=? LIMIT 1""",
                (bid,bid,bid)).fetchone():
            return False
        begin = posted
        end = begin + row["ends"] - row["starts"]
        if db.execute(f"SELECT 1 FROM bookings WHERE code=? AND {OVERLAPS_BOOKING} LIMIT 1",
                      (row["code"],end,begin)).fetchone():
            return False
        db.execute("INSERT INTO room_rebook_events VALUES(?,?,'arrival',?)", (bid,mid,posted))
        db.execute("UPDATE bookings SET state='sent',starts=?,ends=? WHERE id=?", (begin,end,bid))
        return True

    def waiting_room_arrivals(self, instant):
        stamp = _timestamp(instant)
        with self._lock:
            return self._db.execute("""SELECT DISTINCT b.code,o.flags FROM room_rebook_events e
                JOIN bookings b ON b.id=e.booking_id JOIN duty_members m ON m.code=b.code AND m.day=?
                LEFT JOIN duty_overnight o USING(day,code)
                WHERE e.action='arrival' AND b.state='sent' AND b.starts=e.posted AND e.posted<=?
                AND e.posted+?>? AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                ORDER BY b.code""", (duty_day(instant).isoformat(),stamp,CHECKIN_GRACE_SECONDS,stamp)).fetchall()

    def cancel_pending_room_arrival(self, message):
        """A worker's unquoted CC can close the sole reopened order still awaiting them."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        topic, sender = source_topic(message) or 0, message["from"]["id"]
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes) != 1:
                return
            code = codes[0]
            known = (code,chat,sender) in self.numeric_checkin_scopes or db.execute(
                "SELECT 1 FROM ordinary_visits WHERE code=? AND chat=? AND topic=? AND sender=? LIMIT 1",
                (code,chat,topic,sender)).fetchone()
            if not known:
                return
            rows = db.execute(f"""SELECT b.id FROM bookings b JOIN room_rebook_events e ON e.booking_id=b.id
                WHERE b.code=? AND b.target_chat=? AND e.action='arrival' AND b.starts=e.posted
                AND b.state='sent' AND e.mid<? AND e.posted<=? AND e.posted+?>?
                AND EXISTS(SELECT 1 FROM arrival_prices a WHERE a.chat=? AND a.topic=? AND a.mid=e.mid
                           UNION ALL SELECT 1 FROM ordinary_arrivals a WHERE a.chat=? AND a.topic=? AND a.mid=e.mid)
                AND NOT EXISTS(SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                AND NOT EXISTS(SELECT 1 FROM bookings x WHERE x.code=b.code AND x.id!=b.id
                    AND x.state IN {OCCUPIED} AND x.starts<=? AND x.ends>?) LIMIT 2""",
                (code,chat,mid,posted,CHECKIN_GRACE_SECONDS,posted,chat,topic,chat,topic,posted,posted)).fetchall()
            if len(rows) != 1:
                return
            bid = rows[0][0]
            db.execute("UPDATE bookings SET state='cancelled' WHERE id=?", (bid,))
            db.execute("INSERT INTO room_rebook_events VALUES(?,?,'cancel',?)", (bid,mid,posted))
            return bid

    def note_ordinary_arrival(self, message, target):
        """Keep the exact booking and worker from a desk's native arrival reply."""
        chat = message["chat"]["id"]
        topic = source_topic(message) or 0
        mid, ref = message["message_id"], target.get("message_id", 0)
        mentions = [e.get("user", {}).get("id") for e in message.get("entities", ())
                    if e.get("type") == "text_mention"]
        if not 0 < ref < mid or (source_topic(target) or 0) != topic:
            return
        with self._write() as db:
            row = self._routed_work_reply(self._work_reply_candidates(db, chat, ref, include_retimes=True), chat)
            if row and not row["overnight"] and (row["state"] == "sent" or (
                    row["state"] == "cancelled" and self._restore_room_arrival(db, row, message, target))):
                if len(mentions)==1 and type(mentions[0]) is int and mentions[0]>0:
                    db.execute("INSERT OR IGNORE INTO ordinary_arrivals VALUES(?,?,?,?,?,?)",
                               (chat, topic, mid, message["date"], mentions[0], row["id"]))
                desk = message["from"]["id"]
                if _direct_worker_author(target) and target["from"]["id"] == desk:
                    db.execute("""INSERT OR IGNORE INTO arrival_prices(chat,mid,topic,desk,posted,booking_id)
                                  VALUES(?,?,?,?,?,?)""", (chat,mid,topic,desk,message["date"],row["id"]))

    def note_arrival_price(self, message, amount):
        """Only the desk that replied to the original can confirm this price."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        with self._write() as db:
            rows = db.execute("""SELECT a.mid,a.booking_id FROM arrival_prices a JOIN bookings b ON b.id=a.booking_id
                WHERE a.chat=? AND a.topic=? AND a.desk=? AND a.mid<? AND a.posted BETWEEN ? AND ?
                AND b.state='sent' AND b.starts<=? AND b.ends>? ORDER BY a.mid DESC""",
                (chat,source_topic(message) or 0,message["from"]["id"],mid,posted-900,posted,posted+900,posted)).fetchall()
            if len({r["booking_id"] for r in rows}) == 1:
                db.execute("""UPDATE arrival_prices SET price_mid=?,price_at=?,amount=?
                    WHERE chat=? AND mid=? AND (price_mid IS NULL OR price_mid<?)""",
                    (mid,posted,amount,chat,rows[0]["mid"],mid))
                return True
            return False

    def revise_booking(self, message, reference, *, reply=False):
        """Replace one identified reservation, its occupied slot and its commercial details together."""
        chat, mid = message["chat"]["id"], message["message_id"]
        posted = message["date"]
        version = message.get("edit_date") or posted
        sequence = message.get("_update_id", 0)
        if version < posted or not 0 < reference <= mid:
            return Result("unmatched")
        with self._write() as db:
            ids = db.execute("""SELECT id FROM bookings WHERE source_chat=? AND source_message=?
                UNION SELECT booking_id FROM work_ovn_receipts WHERE chat=? AND message_id=? AND booking_id IS NOT NULL
                UNION SELECT booking_id FROM work_retime_events WHERE chat=? AND message_id=? AND applied=1""",
                (chat,reference,chat,reference,chat,reference)).fetchall()
            if not ids and self.is_source(chat, source_topic(message)):
                ids = db.execute("SELECT min(booking_id) FROM ovn_order_members WHERE order_key=? HAVING count(*)>0",
                                 (f"sp:{chat}:{reference}",)).fetchall()
            if len(ids) != 1:
                return Result("unmatched")
            bid = ids[0][0]
            anchor = db.execute(f"SELECT b.*, {IS_OVERNIGHT_BOOKING} AS overnight FROM bookings b WHERE id=?", (bid,)).fetchone()
            if self.get_route(anchor["code"]) != anchor["target_chat"] or (
                    chat != anchor["target_chat"] and not self.is_source(chat, source_topic(message))):
                return Result("unmatched")
            key_row = db.execute("""SELECT order_key FROM ovn_order_members WHERE booking_id=?
                UNION SELECT order_key FROM pending_ovn_pair_members WHERE booking_id=?""", (bid,bid)).fetchone()
            key = key_row[0] if key_row else None
            members = db.execute("""SELECT * FROM bookings WHERE id IN (
                SELECT booking_id FROM ovn_order_members WHERE order_key=?
                UNION SELECT booking_id FROM pending_ovn_pair_members WHERE order_key=?)""",(key,key)).fetchall() or [anchor]
            for row in members:
                if self.get_route(row["code"]) != row["target_chat"]:
                    return Result("unclear")
                latest = db.execute("""SELECT version,seq,mid FROM booking_revisions WHERE booking_id=?""",(row["id"],)).fetchone()
                if latest and (version, sequence, mid) <= tuple(latest):
                    return Result("stale")
                if db.execute("""SELECT 1 FROM work_retime_events WHERE booking_id=? AND applied=1 AND
                        (posted>? OR (posted=? AND chat=? AND message_id>?))""",(row["id"],version,version,chat,mid)).fetchone():
                    return Result("stale")
            if any(row["state"] != "sent" or row["ends"] <= version for row in members):
                return Result("inactive")
            db.executemany("INSERT OR REPLACE INTO booking_revisions VALUES(?,?,?,?)",
                           [(row["id"],version,sequence,mid) for row in members])
            if not reply and (message.get("text") or message.get("caption") or "").strip().casefold() in {"cc","取消","cancel","cancelled"}:
                if len(members) != 1 or anchor["starts"] <= version:
                    return Result("unclear")
                db.execute("UPDATE bookings SET state='cancelled' WHERE id=?", (bid,))
                return Result("cancelled", self.get(bid))
            try:
                clock = _retime_clock(message) if reply else None
                if clock:
                    old_day = duty_day(datetime.fromtimestamp(anchor["starts"], MYT))
                    start = datetime.combine(old_day + timedelta(days=clock.hour < 3), clock, MYT)
                    updated = Order(anchor["code"],start,anchor["amount"],None,bool(anchor["overnight"]))
                else:
                    updated = None
                    if not reply and not anchor["overnight"] and chat == anchor["target_chat"]:
                        updated = self.different_room_order(message)
                    if updated is None:
                        updated = _booking_revision_fields(message, anchor, reply)
            except (OrderError, MorningFormatError, ValueError):
                updated = None
            if not updated:
                return Result("unclear")
            if isinstance(updated, WorkPair):
                if set(updated.codes) != {r["code"] for r in members} or not updated.amounts or not key:
                    return Result("unclear")
                shares = updated.amounts[:-2]
                amounts = dict(zip(updated.codes, map(str, shares), strict=True))
                base, fee = sum(shares), updated.amounts[-2]
            else:
                if len(members) != 1 or updated.code != anchor["code"]:
                    return Result("unclear")
                if isinstance(updated, WorkOvernight):
                    base, fee = updated.base, updated.supplement
                    amounts = {updated.code:str(base+fee)}
                else:
                    amounts = {updated.code:updated.amount}
                    base, fee = Decimal(updated.amount or "0"), 0
            start = _timestamp(updated.start)
            seconds = updated.minutes * 60 if updated.minutes else anchor["ends"] - anchor["starts"]
            end = start + seconds
            overnight = anchor["overnight"] or not isinstance(updated, Order) or updated.overnight
            day = duty_day(updated.start).isoformat()
            header = db.execute("SELECT * FROM ovn_orders WHERE order_key=?", (key,)).fetchone()
            if header and isinstance(updated, Order):
                # A bare amount cannot distinguish a changed fare from a changed surcharge.
                if header["supplement_rm"] and base != header["total_rm"]:
                    return Result("unclear")
                fee = header["supplement_rm"]
                base -= fee
            for row in members:
                changed_slot = (row["starts"],row["ends"]) != (start,end) or bool(overnight) != bool(anchor["overnight"])
                if changed_slot and (start + 60 <= version or db.execute(
                        "SELECT 1 FROM booking_attendance WHERE booking_id=?", (row["id"],)).fetchone()):
                    return Result("inactive")
                hold = start - (OVERNIGHT_LEAD_SECONDS if overnight else 0)
                if changed_slot and db.execute(f"""SELECT 1 FROM bookings b WHERE b.code=:code AND b.id!=:id
                        AND b.state IN {OCCUPIED} AND b.ends>:hold AND (b.starts<:end OR
                        (b.starts<:lead AND {IS_OVERNIGHT_BOOKING}))
                        UNION ALL SELECT 1 FROM booking_time_blocks WHERE code=:code AND starts<:end AND ends>:hold
                        AND waiting_for IS NOT :id AND NOT EXISTS (SELECT 1 FROM early_bookings q WHERE
                            q.booking_id=:id AND opening_revision<=q.posted AND q.scheduled<ends) LIMIT 1""",
                        dict(code=row["code"],id=row["id"],hold=hold,end=end,lead=end+OVERNIGHT_LEAD_SECONDS)).fetchone():
                    return Result("conflict")
            db.executemany("UPDATE bookings SET starts=?,ends=?,amount=? WHERE id=?",
                           [(start,end,amounts[r["code"]],r["id"]) for r in members])
            if isinstance(updated,(WorkOvernight,WorkPair)):
                agent = updated.agent if updated.agent not in ("","未注明") else (header["agent"] if header else "未注明")
                key = key or f"work:{chat}:{reference}"
                db.execute("""INSERT INTO ovn_orders VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(order_key) DO UPDATE SET
                    duty_day=excluded.duty_day,agent=excluded.agent,service=excluded.service,base_rm=excluded.base_rm,
                    supplement_rm=excluded.supplement_rm,total_rm=excluded.total_rm""",
                    (key,day,agent,"worker group",updated.service,base,fee,base+fee))
                db.executemany("INSERT OR IGNORE INTO ovn_order_members VALUES(?,?)",[(r["id"],key) for r in members])
                db.execute("DELETE FROM pending_ovn_pair_members WHERE order_key=?", (key,))
                if isinstance(updated, WorkOvernight) and _ARRIVAL_PACKAGE.match(message.get("text") or message.get("caption") or ""):
                    db.execute("DELETE FROM work_ovn_originals WHERE order_key=?", (key,))
                    self._remember_work_original(db, key, updated)
                    db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)", (chat, mid, bid))
            elif header:
                service = header["service"]
                if seconds != anchor["ends"] - anchor["starts"]:
                    term = f"{seconds//3600}H" if seconds%3600==0 else f"{seconds//60}min"
                    service = re.sub(r"(OVN\s+)\d+(?:H|min)(?:\s*\d+S)?",lambda m:m[1]+term,service,count=1,flags=_FLAGS)
                db.execute("""UPDATE ovn_orders SET duty_day=?,service=?,base_rm=?,supplement_rm=?,total_rm=?
                            WHERE order_key=?""",(day,service,str(base),fee,str(base+fee),key))
            if overnight:
                db.execute("UPDATE ovn_booking_tags SET duty_day=? WHERE booking_id=?", (day,bid))
                if not key:
                    db.execute("INSERT OR IGNORE INTO ovn_booking_tags VALUES(?,?,?)",
                               (bid,day,_sp_source_title(message["chat"].get("title") or "") if chat!=anchor["target_chat"] else ""))
            for row in members:
                if row["starts"] != start or overnight != bool(anchor["overnight"]):
                    db.execute("DELETE FROM early_bookings WHERE booking_id=?", (row["id"],))
                    if not overnight:
                        self._track_early_booking(db,row["id"],version,source_topic(message))
            db.execute("""INSERT INTO work_retime_events VALUES(?,?,?,?,1) ON CONFLICT(chat,message_id)
                DO UPDATE SET posted=excluded.posted,applied=1""",(chat,mid,version,bid))
            return Result("revised",self.get(bid))

    def reschedule_work_reply(self, chat, mid, original_mid, clock_time, posted):
        """Move the original appointment and its active co-booked workers in one transaction."""
        if not (type(original_mid) is int and type(mid) is int and 0 < original_mid < mid
                and type(posted) is int and (clock_time.hour >= 11 or clock_time.hour < 3)):
            return Result("unmatched")
        with self._write() as db:
            rows = self._work_reply_candidates(db, chat, original_mid, include_retimes=True)
            anchor = self._routed_work_reply(rows, chat)
            if anchor is None:
                return Result("unmatched")
            if not db.execute(
                    "INSERT OR IGNORE INTO work_retime_events(chat,message_id,posted,booking_id) VALUES(?,?,?,?)",
                    (chat, mid, posted, anchor["id"])).rowcount:
                return Result("duplicate")
            if anchor["state"] != "sent" or anchor["ends"] <= posted:
                return Result("inactive")
            members = db.execute(
                f"""WITH members AS (
                        SELECT booking_id,order_key FROM ovn_order_members
                        UNION SELECT booking_id,order_key FROM pending_ovn_pair_members
                    )
                    SELECT b.*, {IS_OVERNIGHT_BOOKING} AS overnight FROM bookings b
                    WHERE b.state IN {OCCUPIED} AND b.id IN (
                        SELECT related.booking_id FROM members original JOIN members related USING(order_key)
                        WHERE original.booking_id=?)""", (anchor["id"],)).fetchall() or [anchor]
            day = duty_day(datetime.fromtimestamp(anchor["starts"], MYT))
            start = _timestamp(datetime.combine(day + timedelta(days=clock_time.hour < 3), clock_time, MYT))
            if start + 60 <= posted:
                return Result("past")
            for row in members:
                if db.execute("SELECT 1 FROM booking_revisions WHERE booking_id=? AND version>?",
                              (row["id"],posted)).fetchone():
                    return Result("stale")
                if (row["state"] != "sent" or self.get_route(row["code"]) != row["target_chat"]
                        or row["starts"] != anchor["starts"]):
                    return Result("unmatched_group")
                if db.execute(
                        """SELECT 1 FROM work_retime_events WHERE booking_id=? AND applied=1
                           AND (posted>? OR (posted=? AND chat=? AND message_id>?)) LIMIT 1""",
                        (row["id"], posted, posted, chat, mid)).fetchone():
                    return Result("stale")
                end = start + (row["ends"] - row["starts"])
                hold = start - (OVERNIGHT_LEAD_SECONDS if row["overnight"] else 0)
                if start != row["starts"] and db.execute(
                        f"""SELECT 1 FROM bookings b WHERE b.code=:code AND b.id!=:id AND b.state IN {OCCUPIED}
                            AND b.ends>:hold AND (b.starts<:end OR (b.starts<:lead AND {IS_OVERNIGHT_BOOKING}))
                            UNION ALL SELECT 1 FROM booking_time_blocks WHERE code=:code AND starts<:end AND ends>:hold
                        AND waiting_for IS NOT :id AND NOT EXISTS (SELECT 1 FROM early_bookings q WHERE
                            q.booking_id=:id AND opening_revision<=q.posted AND q.scheduled<ends)
                            LIMIT 1""", {"code": row["code"], "id": row["id"], "hold": hold,
                                         "end": end, "lead": end + OVERNIGHT_LEAD_SECONDS}).fetchone():
                    return Result("conflict")
            db.executemany("UPDATE bookings SET starts=?, ends=ends-starts+? WHERE id=?",
                           [(start, start, row["id"]) for row in members])
            for row in members:
                if start != row["starts"]:
                    old = db.execute("SELECT topic FROM early_bookings WHERE booking_id=?", (row["id"],)).fetchone()
                    db.execute("DELETE FROM early_bookings WHERE booking_id=?", (row["id"],))
                    self._track_early_booking(db,row["id"],posted,old[0] if old else 0)
            db.execute("UPDATE work_retime_events SET applied=1 WHERE chat=? AND message_id=?", (chat, mid))
            return Result("rescheduled", self.get(anchor["id"]))

    def trial_cancel(self, message, clock):
        """Freeze the evidence before an ordinary cancellation changes it."""
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        local = datetime.fromtimestamp(posted, MYT)
        day = duty_day(local)
        closes = _timestamp(datetime.combine(day + timedelta(days=1), time(3), MYT))
        params = dict(chat=chat, mid=mid, posted=posted, day=day.isoformat(), closes=closes)
        with self._write() as db:
            codes = self.work_codes(chat)
            if len(codes) != 1 or self.has_source(chat) or self.is_roster_feed(chat) or source_topic(message):
                return
            if db.execute("SELECT 1 FROM cc_trials WHERE chat=? AND mid=?", (chat, mid)).fetchone():
                return
            rows = db.execute(f"""SELECT id, starts, ends, state FROM bookings WHERE target_chat=:chat
                    AND code=:code AND state IN {OCCUPIED} AND ends>:posted AND starts<:closes
                    ORDER BY starts,id""", dict(params,code=codes[0])).fetchall()
            other = db.execute("""SELECT 1 FROM mirror_candidate_status WHERE chat=:chat AND day=:day
                    AND deadline>:posted AND closed IS NULL AND peer_checkin IS NULL
                UNION ALL SELECT 1 FROM work_extensions WHERE chat=:chat AND day=:day AND status='pending'
                UNION ALL SELECT 1 FROM work_outcalls WHERE chat=:chat AND closing>:posted AND cancelled=0 AND booking_id IS NULL
                UNION ALL SELECT 1 FROM room_requests WHERE chat=:chat AND closed=0 AND posted>=:opens LIMIT 1""",
                dict(params, opens=closes-86400)).fetchone()
            matching = rows if clock is None else [
                r for r in rows if datetime.fromtimestamp(r["starts"], MYT).time() in clock]
            proposed = None
            decision = 'review'
            if not other and len(matching)==1:
                row = matching[0]
                if row["state"]=="sent" and row["starts"]>posted:
                    proposed, decision = row["id"], 'candidate'
            if not other and not matching:
                decision = 'no_match'
            reply = message.get("reply_to_message") or {}
            quoted = None
            if reply.get("chat", {}).get("id")==chat and type(reply.get("message_id")) is int:
                anchors = self._work_reply_candidates(db, chat, reply["message_id"], include_retimes=True)
                anchor = self._routed_work_reply(anchors, chat)
                if anchor is not None:
                    quoted = anchor["id"]
            snapshots = [(r["id"],r["starts"],r["ends"]) for r in matching if r["state"]=="sent" and r["starts"]>posted]
            cur = db.execute("INSERT INTO cc_trials(chat,mid,posted,code,candidates,proposed,quoted,had_reply,decision) "
                             "VALUES(?,?,?,?,?,?,?,?,?)", (chat,mid,posted,codes[0],json.dumps(snapshots),proposed,
                                                          quoted,int(bool(reply)),decision))
            if not reply:
                return cur.lastrowid, codes[0], snapshots

    def resolve_cc_trial(self, case, choice, now):
        with self._write() as db:
            row = db.execute("SELECT * FROM cc_trials WHERE rowid=?", (case,)).fetchone()
            if row is None or row["resolved"] is not None or row["had_reply"]:
                return "此项已处理或已失效。"
            if choice:
                if self.work_codes(row["chat"]) != [row["code"]]:
                    return "编号群绑定已有变化，请重新核对。"
                slots = {i:(a,b) for i,a,b in json.loads(row["candidates"])}
                if choice not in slots:
                    return "此单不在当时的候选名单中。"
                start,end = slots[choice]
                if (_timestamp(now)>=start or duty_day(now)!=duty_day(datetime.fromtimestamp(row["posted"],MYT))
                        or not db.execute("""UPDATE bookings SET state='cancelled' WHERE id=? AND code=? AND target_chat=?
                              AND starts=? AND ends=? AND state='sent'""",
                              (choice,row["code"],row["chat"],start,end)).rowcount):
                    return "此单的时间或状态已变，请核对当前预约。"
            db.execute("UPDATE cc_trials SET resolved=? WHERE rowid=?", (str(choice),case))
            return f"已取消 {row['code']} 的预约 #{choice}。" if choice else "已保留全部预约。"

    def cc_trial_report(self, day):
        start = _timestamp(datetime.combine(day,time(3),MYT))
        with self._lock:
            rows = self._db.execute("SELECT * FROM cc_trials WHERE posted>=? AND posted<?",
                                    (start,start+86400)).fetchall()
        predictions = [r for r in rows if r["proposed"] is not None]
        checked = [r for r in predictions if r["quoted"] is not None or r["resolved"] is not None]
        correct = sum((r["quoted"] if r["quoted"] is not None else int(r["resolved"]))==r["proposed"] for r in checked)
        return (f"{day:%d/%m} CC 试跑 · 共 {len(rows)} 条，未引用 {sum(not r['had_reply'] for r in rows)} 条。"
                f"\n唯一候选 {len(predictions)}，需核对或没有匹配 {len(rows)-len(predictions)}。"
                f"\n与引用或负责人选择一致 {correct}，不一致 {len(checked)-correct}，候选尚无对照 {len(predictions)-len(checked)}。"
                "\n试跑只记录判断，不会自动取消。")

    def cancel_work_reply(self, chat, command_mid, original_mid, *, quoted_order=None):
        """Cancel exactly one currently routed member, based only on native message provenance."""
        if (type(command_mid) is not int or command_mid <= 0 or type(original_mid) is not int
                or not 0 < original_mid < command_mid):
            return Result("unmatched")
        with self._write() as db:
            if not self.is_destination(chat):
                return Result("wrong_group")
            if not db.execute("INSERT OR IGNORE INTO work_cancel_events(chat,message_id) VALUES(?,?)",
                              (chat, command_mid)).rowcount:
                return Result("duplicate")
            pending = db.execute(
                """UPDATE work_extensions SET status='cancelled' WHERE chat=? AND message_id=? AND status='pending'
                   AND EXISTS(SELECT 1 FROM routes WHERE code=work_extensions.code AND target=work_extensions.chat)""",
                (chat, original_mid),
            )
            if pending.rowcount:
                return Result("cancelled_pending")
            room = db.execute("UPDATE room_requests SET closed=1 WHERE chat=? AND mid=? AND closed=0",
                              (chat,original_mid))
            if room.rowcount:
                return Result("cancelled_room")
            trip = db.execute(
                """UPDATE work_outcalls SET cancelled=1 WHERE chat=? AND cancelled=0 AND booking_id IS NULL
                   AND original=(SELECT original FROM work_outcall_events WHERE chat=? AND mid=?)
                   AND EXISTS (SELECT 1 FROM routes WHERE code=work_outcalls.code AND target=work_outcalls.chat)""",
                (chat,chat,original_mid),
            )
            if trip.rowcount:
                return Result("cancelled_outcall")
            rows = self._work_reply_candidates(db, chat, original_mid, include_retimes=True)
            booking = _booking(self._routed_work_reply(rows, chat))
            if booking is None:
                if rows or not quoted_order:
                    return Result("unmatched")
                if self.get_route(quoted_order.code) != chat:
                    return Result("wrong_code")
                # This original has no booking anchor. Remember its withdrawal so a delayed
                # Telegram update or /record cannot recreate it. Never cancel by price or time.
                db.execute("INSERT OR IGNORE INTO work_ovn_receipts(chat,message_id) VALUES(?,?)",
                           (chat, original_mid))
                begin = _timestamp(quoted_order.start)
                end = begin + (quoted_order.minutes or 60) * 60
                overlaps = db.execute(f"SELECT 1 FROM bookings WHERE code=? AND {OVERLAPS_BOOKING} LIMIT 1",
                                      (quoted_order.code, end, begin)).fetchone()
                return Result("unbooked_overlap" if overlaps else "unbooked")
            changed = db.execute(f"UPDATE bookings SET state='cancelled' WHERE id=? AND state IN {OCCUPIED}",
                                 (booking.id,)).rowcount
            db.execute("INSERT OR IGNORE INTO room_rebook_events VALUES(?,?,'cancel',NULL)", (booking.id,command_mid))
            if not changed:
                return Result("inactive", booking)
            others = db.execute(
                f"""WITH members AS (
                    SELECT booking_id,order_key FROM ovn_order_members
                    UNION ALL SELECT booking_id,order_key FROM pending_ovn_pair_members
                    ) SELECT 1 FROM members m JOIN members other USING(order_key)
                    JOIN bookings b ON b.id=other.booking_id
                    WHERE m.booking_id=? AND b.id!=? AND b.state IN {OCCUPIED} LIMIT 1""",
                (booking.id, booking.id),
            ).fetchone()
            return Result("partial" if others else "cancelled", self.get(booking.id))

    def cancel(self, booking_id):
        with self._write() as db:
            return db.execute(
                f"UPDATE bookings SET state='cancelled' WHERE id=? AND state IN {OCCUPIED}",
                (booking_id,),
            ).rowcount == 1

    def release_no_shows(self, now):
        """Expire an active reservation against its current start in the same transaction as the audit."""
        stamp = _timestamp(now)
        with self._write() as db:
            db.execute("INSERT OR IGNORE INTO no_show_policy VALUES(1,?)", (stamp,))
            rows = db.execute(f"""SELECT b.id,coalesce(w.answer_by,b.starts+:grace) AS deadline FROM bookings b
                LEFT JOIN booking_waits w ON w.booking_id=b.id
                WHERE b.state IN {OCCUPIED}
                  AND ((w.booking_id IS NULL AND b.starts<=:now-:grace
                        AND b.ends>(SELECT enabled_at FROM no_show_policy WHERE singleton=1))
                       OR (w.prompt_mid IS NOT NULL AND w.answer_by<=:now
                           AND EXISTS (SELECT 1 FROM routes r WHERE r.code=b.code AND r.target=w.chat)))
                  AND NOT EXISTS (SELECT 1 FROM ordinary_visits v WHERE v.booking_id=b.id)
                  AND NOT EXISTS (SELECT 1 FROM booking_attendance a WHERE a.booking_id=b.id)
                  AND NOT EXISTS (SELECT 1 FROM work_outcalls o WHERE o.booking_id=b.id)
                  AND NOT EXISTS (SELECT 1 FROM work_extensions e WHERE e.chat=b.source_chat
                                  AND e.message_id=b.source_message AND e.status='started')
                """, {"now":stamp,"grace":CHECKIN_GRACE_SECONDS}).fetchall()
            for row in rows:
                self._open_early_shift(db,row["id"],row["deadline"])
                db.execute("INSERT OR REPLACE INTO no_show_releases VALUES(?,?,?)",
                           (row["id"],row["deadline"],stamp))
                db.execute("UPDATE bookings SET state='cancelled' WHERE id=?", (row["id"],))
            return len(rows)

    def record_named_checkin(self, message, text):
        package = _NAMED_CHECKIN.fullmatch(text.strip())
        if not package or message.get("edit_date") or not _direct_worker_author(message, allow_quote=True):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        code, minutes = package[1].upper(), int(package[2]) * 60
        target = message.get("reply_to_message") or {}
        room = self.work_codes(chat) == [code]
        if not room and not (self.is_ovn_source(chat, source_topic(message)) and target):
            return False
        if target and (target.get("chat", {}).get("id") != chat or source_topic(target) != source_topic(message)
                       or not 0 < target.get("message_id",0) < mid):
            return False
        with self._write() as db:
            rows = db.execute("""SELECT b.id FROM bookings b JOIN routes r ON b.code=r.code AND b.target_chat=r.target
                WHERE b.code=? AND b.state='sent' AND b.starts BETWEEN ? AND ? AND b.ends-b.starts=?
                AND b.ends>?""", (code,posted-900,posted+900,minutes*60,posted)).fetchall()
            if len(rows) != 1:
                return False
            bid = rows[0][0]
            if target:
                anchors = self._work_reply_candidates(db, chat, target["message_id"], include_retimes=True)
                if anchors and any(r["id"] != bid for r in anchors):
                    return False
            db.execute("INSERT OR IGNORE INTO booking_attendance VALUES(?,?,?,?)", (bid,chat,mid,posted))
            if room:
                db.execute("UPDATE bookings SET starts=min(starts,?) WHERE id=?", (posted//60*60,bid))
            db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)", (chat,mid,bid))
            db.execute("DELETE FROM booking_waits WHERE booking_id=?", (bid,))
            return True

    def finish_named_checkin(self, message, text):
        body = re.sub(r"[ \t]+#b$", "", text.strip(), flags=_FLAGS)
        departure = _NUMBERED_OUT.fullmatch(body)
        if not (departure or body.lower() == "out") or not _direct_worker_author(message):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        codes = self.work_codes(chat)
        if len(codes) != 1 or self.is_ovn_source(chat, source_topic(message)):
            return False
        with self._write() as db:
            rows = db.execute(f"""SELECT b.id,b.starts,b.amount,a.mid,a.chat,a.posted,i.body
                FROM bookings b LEFT JOIN booking_attendance a ON a.booking_id=b.id
                LEFT JOIN booking_intake i ON i.chat=a.chat AND i.mid=a.mid
                WHERE b.code=? AND b.target_chat=? AND b.state IN {OCCUPIED} AND b.starts<=? AND b.ends>?""",
                (codes[0],chat,posted,posted)).fetchall()
            if len(rows) != 1:
                return False
            row = rows[0]
            if not row["body"] or not _NAMED_CHECKIN.fullmatch(row["body"]) or posted <= row["posted"]:
                return False
            target = message.get("reply_to_message")
            if target and (target.get("chat", {}).get("id") != chat or source_topic(target) != source_topic(message)
                           or row["id"] not in {r["id"] for r in self._work_reply_candidates(db,chat,target["message_id"])}):
                return False
            if departure and departure["amount"] and Decimal(departure["amount"]) != Decimal(row["amount"]):
                return False
            if db.execute("SELECT 1 FROM ordinary_visits WHERE booking_id=?", (row["id"],)).fetchone():
                return False
            if not db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)", (chat,mid,row["id"])).rowcount:
                return False
            db.execute("UPDATE bookings SET ends=? WHERE id=?", (max(row["starts"]+1,posted//60*60),row["id"]))
            return True

    def restore_paid_dispatch_receipts(self, day):
        """Use the original room message and the actual Telegram reply, including after midnight."""
        with self._lock:
            receipts=self._db.execute("""SELECT i.* FROM booking_intake i JOIN booking_intake o
                ON o.chat=i.chat AND o.mid=i.reply_mid AND o.topic=i.topic AND o.day=i.day AND o.code=i.code
                WHERE i.day=? AND i.source='room' AND o.source='room' AND i.revision=i.posted
                AND o.body LIKE '%已付%' AND i.body LIKE '%in%' AND NOT EXISTS
                (SELECT 1 FROM ovn_payments p WHERE p.chat=i.chat AND p.mid=i.mid)""",(day.isoformat(),)).fetchall()
        for row in receipts:
            chat={"id":row["chat"]}
            topic={"is_topic_message":True,"message_thread_id":row["topic"]} if row["topic"] else {}
            message={"chat":chat,"message_id":row["mid"],"date":row["posted"],**topic,
                     "reply_to_message":{"chat":chat,"message_id":row["reply_mid"],**topic}}
            if self._match_group_checkin(message,row["body"]):
                print(f"Reconciled native prepaid OVN code={row['code']} order={row['reply_mid']} receipt={row['mid']}",flush=True)

    def _recover_paid_dispatch(self, db, message, day, code, base, fee):
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        target=message.get("reply_to_message") or {}
        ref=target.get("message_id",0)
        if target.get("chat",{}).get("id")!=chat or not 0<ref<mid or source_topic(target)!=source_topic(message):
            return
        topic=source_topic(message) or 0
        root=db.execute("""SELECT body,posted FROM booking_intake WHERE chat=? AND mid=? AND topic=?
            AND day=? AND code=? AND source='room' AND posted<=?""",(chat,ref,topic,day.isoformat(),code,posted)).fetchone()
        if not root or not _DRIVER_COLLECTION.fullmatch(root["body"].strip()):
            return
        fields=_room_dispatch_patch(root["body"],code,root["posted"])
        if not fields or (int(fields["price"]),fields["fee"])!=(base,fee):
            return
        if db.execute("SELECT 1 FROM room_dispatches WHERE chat=? AND mid=? AND closed=1",(chat,ref)).fetchone():
            return
        existing=self._work_reply_candidates(db,chat,ref)
        if existing:
            return  # The normal receipt matcher validates the linked order and its state.
        linked=db.execute("""SELECT body,mid,posted FROM booking_intake WHERE chat=? AND topic=? AND code=?
            AND source='room' AND day=? AND mid>? AND mid<? AND posted BETWEEN ? AND ? ORDER BY mid""",
            (chat,topic,code,day.isoformat(),ref,mid,root["posted"],posted)).fetchall()
        observed=[]
        for row in linked:
            if _WAIT_CANCEL.fullmatch(row["body"].strip()) or _DRIVER_COLLECTION.fullmatch(row["body"].strip()):
                return
            signal=_canonical_work_checkin(row["body"]) or (_historical_work_signal(row["body"]) or (None,None))[0]
            if signal:
                if not signal.startswith("in"):
                    return
                observed.append(row)
        if len(observed)>1 or (observed and posted-observed[0]["posted"]>3600):
            return
        start=(observed[0]["posted"] if observed else posted)//60*60
        if observed and self._work_reply_candidates(db,chat,observed[0]["mid"]):
            return
        if db.execute("""SELECT 1 FROM bookings WHERE code=? AND state IN ('sent','held','sending','uncertain')
            AND starts<=? AND ends>?""",(code,start,start)).fetchone():
            return
        order=WorkOvernight(code,"编号群",datetime.fromtimestamp(start,MYT),int(fields["hours"])*60,
                            _dispatch_service(fields),base,fee)
        if self.record_work_overnight(chat,ref,order)!="recorded":
            return
        booking=self.lookup(chat,ref)
        db.execute("UPDATE room_dispatches SET booking_id=? WHERE chat=? AND mid=?",(booking.id,chat,ref))
        if observed:
            worker=observed[0]
            db.execute("INSERT OR IGNORE INTO work_ovn_receipts VALUES(?,?,?)",(chat,worker["mid"],booking.id))
            db.execute("INSERT OR IGNORE INTO booking_attendance VALUES(?,?,?,?)",(booking.id,chat,worker["mid"],worker["posted"]))

    def record_group_checkin(self, message, text):
        """An itemized cash/bank IN receipt can confirm several members of one overnight."""
        if len(text)>500 or not _direct_worker_author(message) or message.get("edit_date"):
            return
        return self._match_group_checkin(message, text)

    def _match_group_checkin(self, message, text):
        lines = [s.strip() for s in text.splitlines() if s.strip()]
        if len(lines)!=4 or not _FIELD_DATE.fullmatch(lines[0]):
            return
        codes = re.fullmatch(r"((?:[\w-]+[ +/]+)*[\w-]+)\s+in",lines[1],_FLAGS)
        paid = re.fullmatch(r"(?:cash|bank|transfer|duitnow|tng|gx)\s+(?:RM\s*)?([\d,]+)\s*[✅✔️]*",lines[3],_FLAGS)
        if not codes or not paid or not re.fullmatch(r"\d+(?:\s*\+\s*\d+)+",lines[2]):
            return
        members = re.split(r"[ +/]+",codes[1].upper())
        parts = [int(i) for i in lines[2].split("+")]
        if len(set(members))!=len(members) or len(parts)!=len(members)+1 or sum(parts)!=int(paid[1].replace(",","") or 0):
            return
        stamp,chat = message["date"],message["chat"]["id"]
        day = duty_day(datetime.fromtimestamp(stamp,MYT))
        date_fields = _FIELD_DATE.fullmatch(lines[0])
        d,m,y = date_fields.groups()
        if (int(d),int(m))!=(day.day,day.month) or y and int(y) not in (day.year,day.year%100):
            return
        with self._write() as db:
            local = self.work_codes(chat)
            if len(local)!=1 or local[0] not in members:
                return
            if members==local and message.get("reply_to_message"):
                self._recover_paid_dispatch(db,message,day,local[0],parts[0],parts[-1])
            rows = db.execute("""SELECT b.id,b.code,b.amount,b.state,o.order_key FROM ovn_orders o
                JOIN ovn_order_members m USING(order_key) JOIN bookings b ON b.id=m.booking_id
                WHERE o.duty_day=? AND o.total_rm=? AND o.supplement_rm=? AND EXISTS
                  (SELECT 1 FROM ovn_order_members x JOIN bookings z ON z.id=x.booking_id
                   WHERE x.order_key=o.order_key AND z.target_chat=? AND z.starts BETWEEN ? AND ?)""",
                (day.isoformat(),sum(parts),parts[-1],chat,stamp-3600,stamp+3600)).fetchall()
            wanted = dict(zip(members, map(str,parts[:-1])))
            orders = {}
            for row in rows:
                orders.setdefault(row["order_key"], []).append(row)
            matches = [group for group in orders.values() if {r["code"]:r["amount"] for r in group}==wanted]
            if len(members) == 1:
                # Some single-worker orders store the full price on the member.
                # The header already matched the receipt total and supplement.
                matches = [group for group in orders.values()
                           if len(group) == 1 and group[0]["code"] == members[0]
                           and group[0]["amount"] in (str(parts[0]), str(sum(parts)))]
                target = message.get("reply_to_message")
                if target:
                    ref = target.get("message_id", 0)
                    if (target.get("chat", {}).get("id") != chat or source_topic(target) != source_topic(message)
                            or not 0 < ref < message["message_id"]):
                        return
                    anchor = self._routed_work_reply(self._work_reply_candidates(db, chat, ref, include_retimes=True), chat)
                    matches = [group for group in matches if anchor and group[0]["id"] == anchor["id"]]
            if len(matches) == 1:
                for member in matches[0]:
                    if member["state"] == "sent":
                        continue
                    if member["state"] != "cancelled" or not db.execute(
                            """SELECT 1 FROM no_show_releases n JOIN bookings b ON b.id=n.booking_id
                               WHERE b.id=? AND n.deadline>=? AND NOT EXISTS(
                                 SELECT 1 FROM work_cancel_events c WHERE c.chat=b.target_chat AND c.message_id>b.target_message)
                               AND NOT EXISTS(SELECT 1 FROM room_rebook_events e WHERE e.booking_id=b.id)
                               AND NOT EXISTS(SELECT 1 FROM bookings other WHERE other.id!=b.id AND other.code=b.code
                                 AND other.state IN ('sent','held','sending','uncertain')
                                 AND other.starts<b.ends AND b.starts<other.ends)""",
                            (member["id"], stamp)).fetchone():
                        return False

                order_key = matches[0][0]["order_key"]
                previous = db.execute("SELECT order_key FROM ovn_payments WHERE chat=? AND mid=?",
                                      (chat, message["message_id"])).fetchone()
                if previous and previous[0] != order_key:
                    return False
                for member in matches[0]:
                    if member["state"] == "cancelled":
                        db.execute("UPDATE bookings SET state='sent' WHERE id=?", (member["id"],))
                        db.execute("DELETE FROM no_show_releases WHERE booking_id=?", (member["id"],))
                db.executemany("INSERT OR IGNORE INTO booking_attendance VALUES(?,?,?,?)",
                               [(r["id"],chat,message["message_id"],stamp) for r in matches[0]])
                db.execute("INSERT OR IGNORE INTO ovn_payments VALUES(?,?,?,?,?,?)",
                           (chat, message["message_id"], order_key, stamp, lines[3].split()[0].upper(), sum(parts)))
                return True



# Small synchronous Telegram Bot API client. Never retries sendMessage implicitly.

class SendRejected(Exception):
    """Telegram explicitly rejected this request."""

    def __init__(self, message, code=None, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class SendUncertain(Exception):
    """The request may have reached Telegram, but delivery cannot be confirmed."""


class BoardMessageMissing(SendRejected):
    """Telegram confirmed that this edit's destination message no longer exists."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Telegram:
    def __init__(self, token, opener=None):
        self._base = "https://api.telegram.org/bot" + parse.quote(token, safe=":") + "/"
        self._open = opener or request.build_opener(NoRedirect()).open

    @staticmethod
    def _decode(method, status, data):
        try:
            body = json.loads(data)
        except (ValueError, UnicodeError):
            body = None

        if isinstance(body, dict):
            if status == 200 and body.get("ok") is True and "result" in body:
                return body["result"]
            code = body.get("error_code")
            if (status < 500 and body.get("ok") is False
                    and type(code) is int and 400 <= code < 500):
                params = body.get("parameters")
                retry = params.get("retry_after") if isinstance(params, dict) else None
                if type(retry) is not int or retry < 0:
                    retry = None
                description = str(body.get("description", "")).lower()
                if method == "editMessageText" and code == 400 and "message is not modified" in description:
                    return True
                if method == "editMessageText" and code == 400 and description == "bad request: message to edit not found":
                    raise BoardMessageMissing("Telegram 找不到原名单消息", code)
                raise SendRejected(f"{method} 被 Telegram 拒绝（{code}）", code, retry)
        raise SendUncertain(f"{method} 未返回有效结果（HTTP {status}）")

    def _call(self, method, payload=None, timeout=20):
        req = request.Request(
            self._base + method,
            data=json.dumps(payload or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # Exceptions from urllib may contain the entire request URL, including the token.
        # Construct public errors without attaching that exception to a traceback.
        try:
            try:
                response = self._open(req, timeout=timeout)
            except error.HTTPError as exc:
                response = exc
            with response:
                status = response.getcode()
                raw = response.read()
        except (OSError, ValueError, EOFError, http.client.HTTPException):
            raise SendUncertain(f"{method} 连接中断，结果未知") from None
        return self._decode(method, status, raw)

    def identity(self):
        info = self._call("getMe")
        if not isinstance(info, dict) or not info.get("username") or type(info.get("id")) is not int:
            raise SendUncertain("getMe 返回资料不完整")
        return info

    def check_webhook(self):
        info = self._call("getWebhookInfo")
        if not isinstance(info, dict) or not isinstance(info.get("url"), str):
            raise SendUncertain("无法核实当前 Webhook 设置")
        return bool(info["url"])

    def poll(self, offset):
        payload = {"timeout": 25, "allowed_updates": ["message", "edited_message"]}
        if offset is not None:
            payload["offset"] = offset
        updates = self._call("getUpdates", payload, timeout=40)
        if not isinstance(updates, list):
            raise SendUncertain("getUpdates 返回格式无效")
        return updates

    def send(self, chat_id, text, reply_to=None, *, message_thread_id=None, preformatted=False,
             reply_markup=None, require_reply=False):
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if preformatted:
            # Bot API entity offsets use UTF-16 code units, including non-BMP emoji.
            payload["entities"] = [{"type": "pre", "offset": 0, "length": len(text.encode("utf-16-le")) // 2}]
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": not require_reply,
            }
        sent = self._call("sendMessage", payload)
        if not isinstance(sent, dict) or type(sent.get("message_id")) is not int:
            raise SendUncertain("Telegram 未返回有效的消息编号")
        return sent["message_id"]


# Route Telegram orders. Only configured groups can receive or place bookings.

def interval(booking):
    finish = "%H:%M" if booking.start.date() == booking.end.date() else "%d/%m/%Y %H:%M"
    return f"{booking.start:%d/%m/%Y %H:%M}–{booking.end.strftime(finish)}"


def group(message):
    return message["chat"]["type"] in {"group", "supergroup"}


def source_topic(message):
    if message.get("is_topic_message") and message.get("message_thread_id"):
        return message["message_thread_id"]
    # General has topic ID 1. A regular reply can have a thread ID of its own.
    return 1 if message.get("chat",{}).get("is_forum") else None


def _sp_source_title(title):
    title = " ".join(title.split())
    label = title.strip(" 🌈\ufe0f") or title
    return "PG（Party Girls）" if label.casefold() == "party girls" else label


def _sp_original(message):
    if not message.get("sender_chat"):
        return _direct_worker_author(message, allow_quote=True)
    # Telegram's anonymous group admins post as the group itself. A linked
    # channel posting into the group is a different source.
    return (message["sender_chat"].get("id") == message["chat"]["id"]
            and not any(message.get(k) for k in ("via_bot", "sender_business_bot", "is_automatic_forward", "external_reply"))
            and not any(k.startswith("forward_") for k in message))


def _sp_overnight_order(message, text):
    if not text or text.startswith("/") or _NONBOOKING.search(text):
        return None
    if message.get("caption") and not message.get("text"):
        # The pair parser verifies mention offsets against the caption.
        message = dict(message, text=message["caption"], entities=message.get("caption_entities") or [])
    posted = datetime.fromtimestamp(message["date"], MYT)
    try:
        compact = parse_compact_overnight(text, posted)
        if compact:
            return compact
        lines = _work_overnight_lines(text)
        if lines:
            return parse_work_overnight(lines, posted)
        pair = parse_work_pair(message)
        if pair:
            return pair
        canonical = parse_order(text, posted, allow_past=True)
        if canonical and canonical.overnight and canonical.minutes:
            return canonical
    except OrderError:
        # The normal SP dispatcher owns booking validation and feedback.
        return None


def _passive_sp_order(message, text):
    # These valid SP originals are matched to work-group orders, while the
    # existing translator/forwarder still receives them in its normal handler.
    return _sp_original(message) and isinstance(_sp_overnight_order(message, text), (WorkOvernight, WorkPair))


_OVN_DATE = r"\d{1,2}/\d{1,2}(?:/\d{4})?"
_OVN_QUERY_ARGS = re.compile(rf"(?P<code>{_CODE})\s+(?P<day>{_OVN_DATE})", _FLAGS)
_OVN_QUESTION = re.compile(
    rf"(?P<code>{_CODE})\s+(?:(?:检查|查|check)\s*)?(?P<day>{_OVN_DATE})\s*"
    r"(?:(?:有没有|有沒有|有|可以接|能接|还有|還有|ada)\s*)?(?:ovn|overnight|过夜|過夜)"
    r"(?:\s*(?:ada(?:\s+(?:sis|bro))?|available|吗|嗎|吗姐|了没|了沒))?\s*[?？]?", _FLAGS)


_ROSTER_PLAN = re.compile(
    rf"(?P<code>\d{{3}}|MM)\s+(?:[A-Za-z. -]+?\s+)?(?P<day>{_OVN_DATE})\s+"
    r"(?P<status>out|work|return|退名单|回归)\s*[.!。]?", _FLAGS)
_ROSTER_PLAN_FIRST = re.compile(
    rf"(?P<day>{_OVN_DATE})\s+(?P<code>\d{{3}}|MM)\s+(?P<status>out|work|return|退名单|回归)", _FLAGS)


def _dated_roster_events(text, posted):
    events = []
    for line in text.splitlines():
        line = re.sub(r"\bcheck in\s+\d{1,2}/\d{1,2},\s*", "", line.strip(), flags=_FLAGS)
        row = _ROSTER_PLAN.fullmatch(line) or _ROSTER_PLAN_FIRST.fullmatch(line)
        if row:
            try:
                day = _reference_day(row["day"], duty_day(posted))
            except (ValueError, OverflowError):
                continue
            status = "out" if row["status"].lower() in {"out", "退名单"} else "work"
            events.append((row["code"].upper(), day, status))
    return events


def _reference_day(value, posted_day):
    if len(value.split("/")) == 3 and len(value.split("/")[-1]) == 2:
        value = value[:-2] + "20" + value[-2:]
    day = _ovn_query_day(value, posted_day)
    if len(value.split("/")) == 2 and (day-posted_day).days > 330:
        day = day.replace(year=day.year-1)
    return day


# A dated prebooking may put the clock before the worker code and price.
_TIME_FIRST_REFERENCE = re.compile(
    rf"(?:book\s+)?{_COMPACT_TIME}\s+(?P<worker>\d{{3}}|MM)\s+"
    r"(?:rm\s*)?\d+(?:\.\d{1,2})?(?:\s*\+\s*\d+(?:\.\d{1,2})?)?\s+"
    r"(?:ovn\s+)?(?:6|8|10|12|24)\s*(?:hours?|hrs?|h)(?:\s*\d+\s*s)?(?:\s+ovn)?", _FLAGS)


_REFERENCE_CONFIRMED = r"(?:已(?:经|經)?(?:确认|確認|订|訂|定)|确认|確認|确定|確定|(?:sudah\s+|dah\s+)?(?:confirm(?:ed)?|booked))"
_REFERENCE_OVN = r"(?:包夜|过夜|過夜|ovn|overnight)"
_REFERENCE_CONFIRM_REPLY = re.compile(
    rf"(?:{_REFERENCE_OVN}\s*)?{_REFERENCE_CONFIRMED}(?:\s*{_REFERENCE_OVN})?"
    rf"(?:了|啦)?(?:\s*[,，]?\s*(?:时间待补|時間待補|time\s+tbc|{_COMPACT_TIME}))?\s*[.!。✅]?", _FLAGS)
_REFERENCE_DETAIL = re.compile(
    rf"(?:(?P<code>\d{{3}}|MM)\s+)?(?:(?P<day>{_OVN_DATE})\s+)?"
    rf"(?:(?:补时间|補時間|时间|時間|改到|改成|time|at|start(?:s)?(?:\s+at)?)\s*[:：]?\s*)?"
    rf"{_COMPACT_TIME}(?:\s+(?P<term>(?:6|8|10|12|24)\s*(?:hours?|hrs?|h|小时|小時)))?\s*[.!。]?", _FLAGS)


def _reference_clock_text(text):
    def clock(match):
        period, hour, minute = match.groups()
        pm = period in {"下午", "晚上", "晚", "傍晚"}
        if period in {"晚上", "晚"} and hour == "12":
            pm = False
        minute = "30" if minute == "半" else (minute or "00")
        return f"{hour}:{int(minute):02d}{'pm' if pm else 'am'}"
    return re.sub(r"(凌晨|早上|上午|下午|晚上|傍晚|晚)\s*(1[0-2]|[1-9])\s*[点點时時]"
                  r"(?:(半|\d{1,2})分?)?", clock, text)


def _dated_reference_rows(text, posted):
    # Only date-specific declarations from the owner's selected prebooking group.
    text = _reference_clock_text(text or "")
    text = re.sub(r"\b(?:time|timing)\s+(?:pending|to be confirmed)\b", "time tbc", text or "", flags=_FLAGS)
    text = re.sub(r"(?:时间|時間|几点|幾點)\s*(?:待确认|待確認|(?:还没|還沒|未|尚未)(?:确定|確定|定|确认|確認))", "时间待补", text)
    if (not text or re.search(r"[?？吗嗎]|能不能|可以吗|还没确认|還沒確認|可不可以|是否|能接|能包夜|可以接|等确认|等確認|(?:尚未|未|没|沒|不)[确確][定认認]|没[有訂订定]|沒有|不要|不[订訂定]|"
                              r"(?:还没|還沒|未|不)\s*(?:confirm|book)|\b(?:not|no|belum|jangan|maybe|if|please confirm|confirm later|nak tanya)\b|有没有|有沒有|待确认|待確認|取消|\b(?:ada|can|available|ask|wait|pending|cancel\w*|cc)\b", text, _FLAGS)):
        return []
    if not re.search(r"\d/\d", text):
        tomorrow = (duty_day(posted) + timedelta(days=1)).strftime("%d/%m/%Y")
        text = re.sub(r"\b(?:tmr|tomorrow)\b|明天|明日", tomorrow, text, flags=_FLAGS)
    stamp = re.search(r"(?<![\d/])(\d{1,2}/\d{1,2}(?:/(?:\d{4}|\d{2}))?)(?![\d/])", text, _FLAGS)
    if not stamp:
        return []
    try:
        day = _reference_day(stamp[1], duty_day(posted))
    except (ValueError, OverflowError):
        return []
    weekday = re.match(r"\s*\(([a-z]+)\)", text[stamp.end():], _FLAGS)
    if weekday and weekday[1].lower() not in {day.strftime("%A").lower(), day.strftime("%a").lower()}:
        return []
    # Codes occupy the leading booking field or start an individual package line.
    tail = text[stamp.end():]
    weekday_cn = re.match(r"\s*(?:星期|礼拜|禮拜|周|週|拜)([一二三四五六日天1-7])(?=\s|$)", tail)
    if weekday_cn:
        label = weekday_cn[1]
        number = int(label) if label.isdigit() else "一二三四五六日".index(label.replace("天", "日")) + 1
        if number != day.isoweekday():
            return []
        tail = tail[weekday_cn.end():]
    body = (text[:stamp.start()] + " " + tail).strip()
    body = re.sub(r"^\([a-z]+\)\s*", "", body, flags=_FLAGS)
    body = re.sub(r"^(?:明天|明日|tmr|tomorrow)\s*", "", body, flags=_FLAGS)
    body = re.sub(r"^的\s*", "", body)
    # Confirmations often precede the codes or join the two codes with 和/、.
    if re.search(_REFERENCE_CONFIRMED, body, _FLAGS):
        body = re.sub(rf"^(?:(?:{_REFERENCE_CONFIRMED}|{_REFERENCE_OVN})[\s:：,，]*)+", "", body, flags=_FLAGS) + (
            " OVN" if re.search(_REFERENCE_OVN, body, _FLAGS) else "")
        body = re.sub(r"(?<=\d)\s*(?:和|及|、|跟|与|與|，|and)\s*(?=\d{3}(?!\d))", " + ", body, flags=_FLAGS)
        body = re.sub(r"(?<=\d)(?=[都已确確包])", " ", body)
    short = re.fullmatch(r"(\d{3}|MM)\s*[^\w\s/?]*", body, _FLAGS)
    if short:
        return [(short[1].upper(),day,None,None)]
    heading = re.match(r"(?:book\s+)?((?:\d{3}|MM)(?:[ +,&]+(?:\d{3}|MM))*)(?=\s|$)", body, _FLAGS)
    codes = re.findall(r"\d{3}|MM", heading[1], _FLAGS) if heading else []
    codes.extend(re.findall(r"^\s*(\d{3}|MM)\s+(?=(?:6|8|10|12)\s*(?:h|小))", body, _FLAGS | re.M))
    codes.extend(re.findall(r"^\s*(\d{3}|MM)\s*[-–]\s*(?:RM\s*)?\d+(?:\.\d+)?\s*$", body, _FLAGS | re.M))
    if not codes and (timed := _TIME_FIRST_REFERENCE.fullmatch(body)):
        codes.append(timed["worker"])
    term = re.search(r"(?<!\d)(6|8|10|12|24)\s*(?:hours?|hrs?|h|jam|(?:个|個)?\s*(?:小时|小時))(?![A-Za-z])", body, _FLAGS)
    if not codes or not (term or re.search(r"\b(?:ovn|overnight)\b|过夜|過夜|包夜", body, _FLAGS)):
        return []
    clocks = list(re.finditer(rf"(?<![0-9]){_COMPACT_TIME}(?![A-Za-z0-9])", body, _FLAGS))
    if len({m["clock"].lower() for m in clocks}) > 1:
        return []
    starts = None
    if clocks:
        try:
            start = _hotel_clock(clocks[0]["clock"], day)
        except MorningFormatError:
            return []
        if start.hour < 3:
            start += timedelta(days=1)
        starts = _timestamp(start)
    if (clocks and term and not re.search(r"\b(?:ovn|overnight)\b|过夜|過夜|包夜", body, _FLAGS)
            and not _crosses_duty_close(start, int(term[1])) and int(term[1]) < 8):
        return []
    return [(code.upper(), day, starts, int(term[1])*60 if term else None) for code in set(codes)]


def _ovn_query_day(value, today):
    fields = [int(n) for n in value.split("/")]
    d, m = fields[:2]
    if len(fields) == 3:
        return date(fields[2], m, d)
    # A short date names the upcoming occurrence, including across New Year.
    year = today.year + ((m, d) < (today.month, today.day))
    return date(year, m, d)


HELP = (
    "在有本机器人的群或话题发 /now 查当班编号接下来一小时的空档，/now 2小时 查两小时。\n"
    "多人 Mirror 单会列在「Mirror 等待」。本群说 No see 会解除本编号等待。一人确认 In 后开始计时，同一张单的其他编号自动解除等待。\n"
    "发 /times 9.30pm 查本营业日指定时间起一小时的空档，查两小时可发 /times 9.30pm 2h。\n"
    "发 /list 222 查看编号 222 本营业日的空档和预约时间。\n"
    "发「251 4/1 ovn ada sis?」或 /ovn 251 4/1 查指定营业日的过夜预约和空档。日期为日/月。\n"
    "发 /ovndates 4/1 查当天名单，发 /ovndates 251 查该编号未来 15 天的过夜预约。\n"
    "发 /ovn 查上午 11 点至凌晨 3 点前可以开单、连续有空 8 小时的当班编号。\n"
    "授权账号也可以私聊发 /now 查当前空档，发 /ovn 查过夜空档，发 /ovnbook 查看本营业日已订过夜单，点「复制表格」复制。\n"
    "在工作编号群直接回复原预约「取消」或「cc」，即可释放该编号的时段。\n"
    "签到会自动匹配预约，找不到唯一原单也会从签到时间占位。私聊 /review 可查本营业日的异常记录。\n"
    "在新 SP 群的 JCIQ 话题发 /sp 开启 OVN 来源匹配，发 /unsp 解除本话题的单独绑定。\n"
    "在早班名单群中回复一份原名单，发 /rosterfeed。这个群里任何人发布的名单都能更新排班。\n"
    "负责人可用 /duty 查看当班名单，用 /duty 编号 编号 更新整份名单。\n"
    "在已绑定接单的 SP 群发 MM 5pm 680 会静默登记预约，默认约 1 小时。两小时单写 MM 5pm 680 2小时 或 2h。查预约用 /agenda MM。\n"
    "负责人在 SP 群或指定接单话题发 /source，在对应的工作群发 /bind MM。\n"
    "私聊设置默认分钟：/duration 60 或 /duration MM 90。填 0 表示逐单询问。\n"
    "补登记已接订单：在 SP 群发 /record MM 5pm 680 1h。\n"
    "人工核实后，负责人可私聊 /delivered 订单号 确认已送达，或 /release 订单号 释放时段。"
)


def can_view_overnight_orders(message, owner, report_user_id):
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    uid = sender.get("id")
    return (chat.get("type") == "private" and type(uid) is int and uid > 0
            and chat.get("id") == uid and not sender.get("is_bot") and not message.get("sender_chat")
            and uid in (owner, report_user_id))


def _report_cell(value):
    cell = " ".join(str(value).split())
    # Preserve a single text cell when pasted into a spreadsheet.
    return "'" + cell if cell.startswith(("=", "+", "-", "@")) else cell


def _csv_row(fields):
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\n").writerow(fields)
    return stream.getvalue().removesuffix("\n")


def _split_report_text(text, limit=4000):
    # UTF-16 units; continuations can be concatenated without losing text.
    encoded = text.encode("utf-16-le")
    start = 0
    while len(encoded) - start > limit * 2:
        stop = start + limit * 2
        if 0xD8 <= encoded[stop - 1] <= 0xDB:
            stop -= 2
        yield encoded[start:stop].decode("utf-16-le")
        start = stop
    yield encoded[start:].decode("utf-16-le")


def _slot_time(value, day):
    clock = str(value.hour % 12 or 12)
    if value.minute or value.second:
        clock += f".{value.minute:02d}"
    if value.second:
        clock += f".{value.second:02d}"
    clock += "am" if value.hour < 12 else "pm"
    days = (value.date() - day).days
    if days not in (0, 1):
        return f"{value:%d/%m} {clock}"
    return clock


def _slot_range(start, end, day):
    end_day = end.date() if start.date() == end.date() else day
    return f"{_slot_time(start, day)}-{_slot_time(end, end_day)}"


def _report_rows(day, orders):
    for order in orders:
        start = datetime.fromtimestamp(order.start, MYT)
        end = datetime.fromtimestamp(order.end, MYT)
        service = order.service + (f"（{order.status}）" if order.status else "")
        source = " ".join((order.agent or order.origin or "未注明").split())
        service = " ".join(service.split())
        slot = "待 In 确认开始时间" if order.status == "外出待签到" else _slot_range(start, end, day)
        slot = order.slot_label or slot
        if order.total is None:
            price = amount = "金额待补"
        else:
            price, amount = f"RM{order.total:,f}", f"{order.total:f}"
            if order.supplement:
                price = f"RM{order.base:,f} + RM{order.supplement:,f} = {price}"
                amount = f"{order.base:f}+{order.supplement:f}={order.total:f}"
        labels = order.codes
        if order.code_flags:
            labels = tuple(f"{flags} {code}" if flags else code
                           for code, flags in zip(order.codes, order.code_flags, strict=True))
        if len(set(order.member_slots)) > 1:
            slot = " / ".join(f"{label} {_slot_range(datetime.fromtimestamp(a, MYT), datetime.fromtimestamp(b, MYT), day)}"
                              for label, (a, b) in zip(labels, order.member_slots, strict=True))
        row = "\n".join((" + ".join(labels) + " · " + source,
                         slot, service, price))
        compact = _csv_row((slot, _report_cell(source),
                            _report_cell("+".join(labels)), _report_cell(service), amount))
        yield row, compact


def _copy_parts(text):
    """Keep complete CSV rows together where possible, preserving every character."""
    part = ""
    for row in text.splitlines(keepends=True):
        if part and len((part + row).encode("utf-16-le")) > 512:
            yield part
            part = ""
        pieces = iter(_split_report_text(part + row, 256))
        part = next(pieces)
        for continuation in pieces:
            yield part
            part = continuation
    if part:
        yield part


def _report_blocks(day, orders):
    header = f"{day:%d/%m} · OVN 已订"
    copy_header = f"{day:%d/%m/%Y} MYT 时段,来源,编号,安排,金额(RM)"
    page, clipboard = header, copy_header
    # A smaller message than Telegram's text limit keeps its inline keyboard short.
    page_units = 1200
    for row, compact in _report_rows(day, orders):
        if page != header and len((page + "\n\n" + row).encode("utf-16-le")) > 2 * page_units:
            yield page, clipboard + "\n"
            page, clipboard = header, ""
        if len((header + "\n\n" + row).encode("utf-16-le")) > 2 * page_units:
            # A single cell can span several messages. Keep the clipboard schema
            # consistent and divide its complete row between those same messages.
            chunks = list(_split_report_text(header + "\n\n" + row, page_units))
            copy_row = clipboard + ("\n" if clipboard else "") + compact
            for i, chunk in enumerate(chunks):
                page = chunk
                start = len(copy_row) * i // len(chunks)
                stop = len(copy_row) * (i + 1) // len(chunks)
                clipboard = copy_row[start:stop]
                if i + 1 < len(chunks):
                    yield page, clipboard
        else:
            page += "\n\n" + row
            clipboard += ("\n" if clipboard else "") + compact
    if not orders:
        page += "\n\n暂无已登记过夜订单"
        clipboard += "\n" + _csv_row(("暂无已登记过夜订单", "", "", "", ""))
    priced = [o.total for o in orders if o.total is not None]
    pending_count = len(orders) - len(priced)
    with localcontext() as money:
        largest = max((len(amount.as_tuple().digits) for amount in priced), default=0)
        money.prec = max(money.prec, largest + len(str(len(orders))) + 2)
        total = sum(priced, Decimal(0))
    member_count = sum(len(order.codes) for order in orders)
    summary = f"{len(orders)} 单 · {member_count} 个编号 · RM{total:,f}"
    note = ""
    if pending_count:
        note = f"{pending_count} 单金额待补"
        summary = f"{len(orders)} 单 · {member_count} 个编号 · {note}"
        if priced:
            summary += f" · 已知 RM{total:,f}"
    copy_summary = _csv_row(("合计", f"{len(orders)} 单", f"{member_count} 个编号", note,
                             f"{total:f}" if priced or not pending_count else "金额待补"))
    if len((page + "\n\n" + summary).encode("utf-16-le")) > 2 * page_units:
        yield page, clipboard + "\n"
        chunks = list(_split_report_text(header + "\n\n" + summary, page_units))
        for i, part in enumerate(chunks):
            start = len(copy_summary) * i // len(chunks)
            stop = len(copy_summary) * (i + 1) // len(chunks)
            yield part, copy_summary[start:stop]
    else:
        with_summary = clipboard + "\n" + copy_summary
        if len(with_summary.encode("utf-16-le")) <= 512 or not orders:
            clipboard = with_summary
        yield page + "\n\n" + summary, clipboard


def overnight_report_pages(day, orders):
    for page, _ in _report_blocks(day, orders):
        yield page


def overnight_report_messages(day, orders):
    pages = [(page, list(_copy_parts(clipboard))) for page, clipboard in _report_blocks(day, orders)]
    count = sum(len(parts) for _, parts in pages)
    index = 0
    for page, parts in pages:
        buttons = []
        for part in parts:
            index += 1
            label = "复制表格" if count == 1 else f"复制表格 {index}/{count}"
            buttons.append({"text": label, "copy_text": {"text": part}})
        yield page, {"inline_keyboard": [buttons[i:i+2] for i in range(0, len(buttons), 2)]}


class BookingBot:
    def __init__(self, ledger, telegram, owner_id, username, clock=None, *, report_user_id=None):
        self.db = ledger
        self.tg = telegram
        self.owner = owner_id
        self.report_user_id = report_user_id
        self.username = username.lower().lstrip("@")
        self.now = clock or (lambda: datetime.now(MYT))

    def reply(self, message, text):
        try:
            self.tg.send(message["chat"]["id"], text, reply_to=message["message_id"])
        except (SendRejected, SendUncertain):
            print("群内回执发送失败，请核对机器人的发言权限或使用 /agenda 查询。", file=sys.stderr)

    def handle(self, message, *, observed=False):
        if not observed:
            self.observe_morning(message)
            if self.observe_work_order(message):
                return
        text = (message.get("text") or "").strip()
        if not text or message.get("from", {}).get("is_bot") and not message.get("sender_chat"):
            return
        if text == "更新" and (group(message) or can_view_overnight_orders(message, self.owner, self.report_user_id)):
            if kind := _replied_board_kind(message, self.username):
                self.show_board(message, kind)
        elif inquiry := _OVN_QUESTION.fullmatch(text):
            if self.owner and (group(message) or can_view_overnight_orders(message, self.owner, self.report_user_id)):
                self.show_dated_overnight(message, inquiry)
        elif text.startswith("/"):
            self.command(message, text)
        elif self.owner and group(message) and self.db.is_source(message["chat"]["id"], source_topic(message)):
            self.order(message, text)

    def on_edit(self, message, *, observed=False):
        if not observed:
            self.observe_morning(message)
            if self.observe_work_order(message, edited=True):
                return
        if not self.owner or not group(message) or not self.db.is_source(message["chat"]["id"], source_topic(message)):
            return
        existing = self.db.lookup(message["chat"]["id"], message["message_id"])
        if existing:
            self.observe_booking_revision(message, True)
            return
        text = (message.get("text") or "").strip()
        if text and not text.startswith("/"):
            self.order(message, text)

    def command(self, message, text):
        parts = text.split()
        command, _, target = parts[0].lower().partition("@")
        if target and target != self.username:
            return
        args = parts[1:]
        chat = message["chat"]["id"]
        topic = source_topic(message)
        private = message["chat"]["type"] == "private"
        sender = message.get("from", {}).get("id")
        owner = bool(self.owner and self.owner == sender and not message.get("sender_chat"))
        if command in {"/now","/ovn","/times","/list","/ovnbook"} and self.owner:
            self.db.release_no_shows(self.now())
        if command in {"/now","/ovn","/times","/list","/ovnbook","/ovndates"} and self.owner:
            self.db.settle_overnight_holds(self.now())
        if command == "/cctest" and can_view_overnight_orders(message, self.owner, self.report_user_id):
            self.reply(message,self.db.cc_trial_report(duty_day(self.now())))
            return
        if command == "/review":
            if (can_view_overnight_orders(message, self.owner, self.report_user_id)
                    and _direct_worker_author(message) and not message.get("edit_date")):
                self.review_orders(message, args)
            return
        if command == "/ovnfeed":
            if owner and group(message) and not args and _direct_worker_author(message):
                self.db.bind_overnight_reference_group(chat)
                self.reply(message, "已绑定本群为按日期查询 OVN 的预订群。")
            return
        if command in {"/sp", "/unsp"}:
            if not owner or message.get("edit_date") or not _direct_worker_author(message):
                return
            if args:
                self.reply(message, f"请进入 SP 群的 JCIQ 话题，单独发送 {command}。")
                return
            status = self.db.set_ovn_topic_for_group(message, enabled=command == "/sp")
            replies = {
                "wrong_topic": "请进入 SP 群的 JCIQ 话题后再发送命令。",
                "reserved": "这个群已用于工作编号或早班名单。请在 SP 群的 JCIQ 话题操作。",
                "added": "已开启本话题的 OVN 来源匹配。",
                "present": "本话题已开启 OVN 来源匹配。",
                "removed": "已解除本话题的 OVN 来源匹配绑定。",
                "absent": "本话题目前没有独立的 OVN 来源匹配绑定。",
            }
            if status == "unauthorized":
                return
            reply = replies[status]
            if status in {"removed", "absent"} and self.db.is_source(chat, topic):
                reply += " 本话题仍通过 /source 接单并识别来源。"
            self.reply(message, reply)
            return
        if command == "/ovnbook":
            if can_view_overnight_orders(message, self.owner, self.report_user_id):
                if args:
                    self.reply(message, "查看本营业日的过夜订单请发送 /ovnbook。")
                else:
                    self.show_overnight_orders(message)
            return
        if command == "/rosterfeed":
            if owner and group(message):
                self.bind_morning(message)
            return
        if command in {"/start", "/id"} and private:
            self.reply(message, f"你的 Telegram 用户 ID 是 {sender}。" + ("\n" + HELP if owner else ""))
            return
        if command in {"/now", "/ovn", "/ovndates", "/times", "/list"}:
            if self.owner and (group(message) or can_view_overnight_orders(message, self.owner, self.report_user_id)):
                if command == "/now":
                    self.show_now(message, " ".join(args))
                elif command == "/ovndates":
                    if len(args) == 1 and (valid_code(args[0]) or re.fullmatch(_OVN_DATE,args[0])):
                        self.show_board(message,"ovndates",args[0])
                    else:
                        self.show_overnight_dates(message, args)
                elif command == "/list":
                    self.show_worker_schedule(message, args)
                elif command == "/times":
                    self.show_times(message, args)
                elif args:
                    inquiry = _OVN_QUERY_ARGS.fullmatch(" ".join(args))
                    if inquiry:
                        self.show_dated_overnight(message, inquiry)
                    else:
                        self.reply(message, "今晚名单请发 /ovn。查指定日期请发 /ovn 251 4/1（日/月）。")
                else:
                    self.show_overnight(message)
            return
        if command == "/duty":
            if owner and (private or (group(message) and self.db.is_source(chat, topic))):
                self.duty(message, args)
            return
        if command == "/agenda" and (owner and private or group(message) and self.db.is_source(chat, topic)):
            if len(args) != 1 or not valid_code(args[0]):
                self.reply(message, "查某个编号的预约，例如 /agenda MM")
                return
            code = args[0].upper()
            rows = self.db.upcoming(code, self.now())
            lines = [f"#{row.id}  {interval(row)}" + ("（待核对送达）" if row.state != "sent" else "")
                     for row in rows[:40]]
            self.reply(message, f"{code} 进行中及接下来的预约\n" + ("\n".join(lines) or "当前没有预约。")
                       + (f"\n只显示最近 40 笔，共 {len(rows)} 笔。" if len(rows) > 40 else ""))
            return
        if (command == "/record" and not args and message.get("reply_to_message") and group(message)
                and self.db.is_destination(chat) and _can_record_work_reply(message, self.owner)):
            self.record_work_reply(message, args)
            return
        if not owner:
            return
        if command == "/help" and private:
            self.reply(message, HELP)
        elif command == "/source" and group(message) and not args:
            if self.db.is_destination(chat):
                self.reply(message, "这个群已经绑定为工作群。请在收订单的 SP 群发送 /source。")
                return
            self.db.add_source(chat, topic=topic)
            self.reply(message, "已绑定本话题为 SP 接单话题。" if topic else "已绑定为 SP 订单群。")
        elif command == "/unsource" and group(message) and not args and self.db.is_source(chat, topic):
            if self.db.set_source(chat, False, topic=topic):
                location = "本话题" if topic else "本群"
                self.reply(message, f"已停止在{location}接收新订单。已有预约仍保留。")
            else:
                self.reply(message, "现有绑定涵盖整个群。请先在要保留的接单话题发 /source，将绑定范围改为话题。")
        elif command == "/bind" and group(message):
            if self.db.has_source(chat) or len(args) != 1 or not valid_code(args[0]):
                self.reply(message, "请在对应的工作群发送 /bind 编号，例如 /bind MM。")
                return
            code = args[0].upper()
            if self.db.get_route(code) not in (None, chat):
                self.reply(message, f"{code} 已绑定其他群。如需改群，负责人先在原群发 /unbind {code}。")
                return
            self.db.set_route(code, chat)
            self.reply(message, f"工作编号 {code} 已绑定本群。")
        elif command == "/unbind" and group(message) and len(args) == 1 and valid_code(args[0]):
            code = args[0].upper()
            if self.db.get_route(code) == chat:
                self.db.unbind(code)
                self.reply(message, f"已解除 {code} 与本群的绑定。原预约仍保留。")
        elif command == "/duration" and private:
            if len(args) not in (1, 2) or not re.fullmatch(r"[0-9]{1,4}", args[-1]) or (
                len(args) == 2 and not valid_code(args[0])
            ) or int(args[-1]) > 1440:
                self.reply(message, "用法：/duration 60 或 /duration MM 90。分钟数为 0–1440。")
                return
            code = args[0].upper() if len(args) == 2 else None
            minutes = int(args[-1])
            self.db.set_default(minutes, code)
            rule = f"默认 {minutes} 分钟" if minutes else "未写时长时在 SP 群询问"
            self.reply(message, f"{code or '全局'}时长设置：{rule}。")
        elif command == "/record" and group(message) and self.db.is_source(chat, topic):
            self.order(message, " ".join(args), manual=True)
        elif command == "/record" and group(message) and self.db.is_destination(chat):
            if _direct_worker_author(message, allow_quote=True):
                self.record_work_reply(message, args)
        elif command in {"/delivered", "/release"} and private:
            if len(args) != 1 or not re.fullmatch(r"[0-9]{1,12}", args[0]):
                self.reply(message, "请在命令后填写预约单号，例如 /release 12。")
                return
            number = int(args[0])
            changed = self.db.cancel(number) if command == "/release" else self.db.mark_sent(number, None)
            self.reply(message, ("已释放预约时段，请确保相关群已收到人工通知。" if command == "/release"
                                 else "已记为人工确认送达。") if changed else "没有可执行这项操作的预约，请核对单号及状态。")

    def show_worker_schedule(self, message, args):
        if len(args) != 1 or not valid_code(args[0]):
            self.reply(message, "请输入工作编号，例如 /list 222。")
            return
        code = args[0].upper()
        if self.db.get_route(code) is None:
            self.reply(message, f"未找到工作编号 {code}。")
            return
        self.show_board(message, "list", code)

    def render_worker_schedule(self, message, code):
        posted = datetime.fromtimestamp(message["date"], MYT) if "date" in message else self.now()
        now = posted.astimezone(MYT).replace(second=0, microsecond=0)
        cutoff = _timestamp(now)
        day = duty_day(now)
        schedule = self.db.worker_schedule(code, day, as_of=_timestamp(posted))
        if schedule.status == "unknown":
            self.reply(message, f"未找到工作编号 {code}。")
            return

        heading = f"{schedule.flags} {code}" if schedule.flags else code
        page = heading
        if schedule.status == "missing_roster":
            reports = self.room_report_lines(day, code)
            page += "\n" + ("编号群已报开工时间（待 Working List）\n" + reports[0]
                            if reports else "当天的上班名单还没录入。")
        elif schedule.status == "off_duty":
            page += "\n当天未排班。"

        untimed = any(row[0] == code for row in self.db.untimed_room_dispatches(posted))
        if untimed:
            paid = any(row[0] == code for row in self.db.untimed_room_dispatches(posted,paid_only=True))
            page += "\n" + (_PAID_OVN_WAIT if paid else "已出单，时间待补")
        waiting = any(row[0] == code for row in self.db.waiting_room_arrivals(posted))
        if waiting:
            page += "\n有单，待签到"
        with self.db._lock:
            arrival = self.db._db.execute("""SELECT w.* FROM booking_waits w JOIN bookings b ON b.id=w.booking_id
                WHERE b.code=? AND w.arrived=1 AND w.posted<=? ORDER BY w.posted DESC LIMIT 1""",
                (code,_timestamp(posted))).fetchone()
        if arrival:
            page += "\n顾客已到，等待签到"
            clock = datetime.fromtimestamp(arrival["answer_by"] or arrival["follow_up"], MYT)
            page += " · " + ("等回复至 " if arrival["answer_by"] else "跟进 ") + _slot_time(clock, day).replace(".",":")
        pending = self.db.pending_delay(code, cutoff)
        if pending:
            page += "\n暂停接单，等待本人回复开工时间。"
        labels = {"working": "working", "free": "free", "booked": "booking", "overnight": "booking (OVN)", "buffer": "Ovn standby",
                  "pause": "暂停接单", "travel": "外出途中", "ovn_only": "只接 OVN"}
        lines = []
        for kind, start, end in schedule.slots:
            if untimed and kind=="free":
                continue
            if end <= _timestamp(posted):
                continue
            if arrival and kind in {"mirror","free"}:
                if not arrival["answer_by"]:
                    continue
                start = max(start,arrival["answer_by"])
                if end <= start:
                    continue
            if (waiting or arrival) and kind == "booked" and start <= _timestamp(posted) < end:
                continue
            if kind == "pause" and pending and end > pending["starts"]:
                continue
            if kind == "mirror":
                begin = datetime.fromtimestamp(max(start, cutoff), MYT)
                lines.append((max(start, cutoff), f"{_slot_time(begin, day)}  Mirror 等待"))
                continue
            if kind == "travelling" and start < cutoff:
                lines.append((cutoff, "外出途中，等待确认开单时间"))
                continue
            start = max(start, cutoff)
            begin = datetime.fromtimestamp(start, MYT)
            if kind == "travelling":
                lines.append((start, f"{_slot_time(begin, day)}  已出发，等待确认开单时间"))
                continue
            finish = datetime.fromtimestamp(end, MYT)
            lines.append((start, f"{_slot_range(begin, finish, day)}  {labels[kind]}"))
        if schedule.ended_at is not None:
            status = "已放工"
            if schedule.ended_at >= cutoff:
                end_label = _slot_time(datetime.fromtimestamp(schedule.ended_at, MYT), day)
                status = f"{end_label}  {status}"
            lines.append((schedule.ended_at, status))
        if not lines and schedule.status == "ok" and not untimed:
            page += "\n本营业日没有可排时段。"
        for _, line in sorted(lines, key=itemgetter(0)):
            if len(page) + len(line) + 1 > 3900:
                self.reply(message, page)
                page = heading
            page += "\n" + line
        self.reply(message, page)

    def show_now(self, message, duration):
        try:
            minutes = query_minutes(duration)
        except OrderError as error:
            self.reply(message, str(error))
            return
        self.show_board(message, "now", duration, minutes)

    def show_board(self, message, kind, duration="", minutes=60):
        if hasattr(self.tg, "publish_board") and (group(message) or can_view_overnight_orders(
                message, self.owner, self.report_user_id)):
            pages = self.board_pages(message, kind, duration, minutes)
            self.tg.publish_board(kind, duration, pages)
        else:
            for page in self.board_pages(message, kind, duration, minutes):
                self.reply(message, _stamp_board(page,self.now()))

    def board_pages(self, message, kind, duration, minutes=None):
        if kind == "ovnbook":
            if not can_view_overnight_orders(message, self.owner, self.report_user_id):
                return []
            day = duty_day(self.now())
            pages=list(overnight_report_messages(day, self.db.overnight_orders(day)))
            with self.db._lock:
                pending=self.db._db.execute("""SELECT d.code,d.fields FROM room_dispatches d JOIN routes r
                    ON r.code=d.code AND r.target=d.chat WHERE d.day=? AND d.closed=0 AND d.booking_id IS NULL
                    AND d.expires>? ORDER BY d.mid""",(day.isoformat(),_timestamp(self.now()))).fetchall()
            waiting=[]
            for row in pending:
                details=json.loads(row["fields"])
                if "collection" in details:
                    continue  # Already itemized in the overnight ledger.
                if details.get("overnight") or (details.get("mode") and int(details.get("hours",0))>=6):
                    waiting.append(f"{row['code']} · "+("时长待补" if "starts" in details else "时间待补"))
            if waiting:
                pages.append(("已出单 · 包夜待补\n"+"\n".join(waiting),None))
            return pages
        output = _PreparedBookingUpdate()
        renderer = BookingBot(self.db, output, self.owner, self.username, self.now,
                              report_user_id=self.report_user_id)
        if kind == "ovn":
            renderer.render_overnight(message)
        elif kind == "ovndates":
            renderer.show_overnight_dates(message,[duration])
        elif kind == "list":
            renderer.render_worker_schedule(message, duration)
        elif kind == "times":
            renderer.render_times(message, duration)
        else:
            renderer.render_now(message, duration, minutes if minutes is not None else query_minutes(duration))
        return [text for _, text, _ in output.replies]

    def render_now(self, message, duration, minutes):
        queried = self.now().astimezone(MYT)
        start = queried.replace(second=0, microsecond=0)
        self.show_available(message, start, minutes, "Now", default_duration=not duration, mirror_at=queried)

    def show_times(self, message, args):
        hint = "请指定本营业日的查询时间，例如 /times 9.30pm。查两小时可发 /times 9.30pm 2h。"
        if not args:
            self.reply(message, hint)
            return
        clock, *duration = args
        if duration and duration[0].lower() in ("am", "pm"):
            clock += duration.pop(0)
        queried = self.now().astimezone(MYT)
        try:
            start = _hotel_clock(clock, duty_day(queried))
            minutes = query_minutes(" ".join(duration), hint=hint)
        except MorningFormatError:
            self.reply(message, hint)
            return
        except OrderError as error:
            self.reply(message, str(error))
            return
        if 3 <= start.hour < 11:
            self.reply(message, "可查询的开始时间是上午 11:00 至凌晨 03:00 前。")
            return
        query = start.strftime("%H:%M")
        if duration:
            query += f" {minutes}min"
        self.show_board(message, "times", query)

    def render_times(self, message, query):
        clock, _, duration = query.partition(" ")
        queried = self.now().astimezone(MYT)
        start = _hotel_clock(clock, duty_day(queried))
        if start.hour < 3:
            start += timedelta(days=1)
        minutes = query_minutes(duration)
        minute = f".{start.minute:02d}" if start.minute else ""
        heading = f"Times {start.hour % 12 or 12}{minute}{'am' if start.hour < 12 else 'pm'}"
        if minutes != 60:
            heading += f" · {minutes // 60}h" if minutes % 60 == 0 else f" · {minutes}min"
        same_minute = start == queried.replace(second=0, microsecond=0)
        self.show_available(message, start, minutes, heading, default_duration=False,
                            mirror_at=queried if same_minute else start)

    def show_available(self, message, start, minutes, heading, *, default_duration=False, mirror_at=None):
        close = datetime.combine(duty_day(start) + timedelta(days=1), time(3), MYT)
        remaining = int((close - start).total_seconds() // 60)
        through_close = default_duration and 0 < remaining < minutes
        if through_close:
            minutes = remaining
        with self.db.read_snapshot():
            starts = self.db.available_starts(start, minutes, through_close=through_close,
                                              as_of=mirror_at if heading == "Now" else None)
            waiting = self.db.mirror_waiting_codes(mirror_at or start)
        if starts is None:
            self.reply_missing_roster(message, start, minutes)
            return
        self.reply_available_starts(message, heading, start, starts, waiting=waiting)

    def room_report_lines(self, day, code=None):
        return [f"{flags + ' ' if flags else ''}{worker}👉{_slot_time(datetime.fromtimestamp(opens, MYT), day)}"
                for worker, opens, flags in self.db.reported_times_before_roster(day, code)]

    def reply_missing_roster(self, message, start, minutes):
        end = start + timedelta(minutes=minutes)
        if duty_day(start) != duty_day(end - timedelta(microseconds=1)):
            self.reply(message, "查询跨过凌晨 3 点换班，所需的上班名单还没齐。")
        else:
            reports = self.room_report_lines(duty_day(start))
            self.reply(message, "\n".join(["编号群已报开工时间（待 Working List）", *reports])
                       if reports else "今天的上班名单还没录入，暂时无法确认谁有空。")

    def duty(self, message, args):
        day = duty_day(self.now())
        if args:
            posted_day = duty_day(datetime.fromtimestamp(message["date"], MYT))
            if posted_day != day:
                self.reply(message, "这条名单来自之前的营业日，请重新发送今天的名单。")
                return
            codes = [] if len(args) == 1 and args[0].lower() == "none" else [x.upper() for x in args]
            for code in codes:
                if not valid_code(code) or self.db.get_route(code) is None:
                    self.reply(message, f"请核对工作编号 {code} 及其群绑定，本次未更改名单。")
                    return
            sent = message["date"]
            self.db.import_duty(day, codes, sent, message["message_id"], sent)
        codes = self.db.read_duty(day)
        roster = "尚未录入" if codes is None else "、".join(codes) or "无人上班"
        self.reply(message, f"{day:%d/%m} 上班名单：{roster}")

    @staticmethod
    def review_reason(row):
        if row["reason"] == "shift":
            return "这条上班或放工消息未能确定生效时间。请本人或负责人直接回复原消息，写「放工」或「上班 9pm」并换成实际时间。"
        if row["reason"] == "checkin":
            if row["hold_ends"] is None:
                return "这条签到没有匹配到唯一可登记的预约。请核对对应的原单、金额和时长。"
            start = datetime.fromtimestamp(row["posted"], MYT).replace(second=0, microsecond=0)
            finish = datetime.fromtimestamp(row["hold_ends"], MYT)
            slot = _slot_range(start, finish, duty_day(start))
            return f"签到占位 · {slot}。请核对对应的原单、金额和时长。"
        if row["reason"] == "conflict":
            return "这个时段已有预约，新单未登记。请核对两单的时间。"
        if row["reason"] == "unparsed":
            return "这条预约尚未登记。请原发单人或负责人直接回复原单，写「编号 时间 金额」，超过一小时请加时长。"
        return f"原单写了 {row['foreign_code']}，与本群绑定不符。请核对编号。"

    def review_orders(self, message, args):
        if args:
            if len(args) != 2 or args[0].lower() != "done" or not re.fullmatch(r"[1-9][0-9]{0,17}", args[1]):
                self.reply(message, "查看原单请发 /review。核实后发 /review done 加核对单号，例如 /review done 12。")
                return
            closed = self.db.close_order_review(int(args[1]))
            self.reply(message, f"核对单 #{args[1]} 已标记完成。" if closed else "这条核对单已处理或不存在。")
            return
        day = duty_day(self.now())
        rows = self.db.open_order_reviews(day)
        heading = f"{day:%d/%m} · 预约待核对"
        with self.db._lock:
            counts=self.db._db.execute("SELECT status,count(*) FROM booking_intake WHERE day=? GROUP BY status",
                                       (day.isoformat(),)).fetchall()
            missed=self.db._db.execute("""SELECT code,chat,mid,status FROM booking_intake WHERE day=?
                AND status IN ('review','waiting','seen') ORDER BY posted""",(day.isoformat(),)).fetchall()
        if counts:
            missing=sum(count for status,count in counts if status in ('seen','review'))
            waiting=sum(count for status,count in counts if status=='waiting')
            total=sum(count for status,count in counts)
            heading+=f"\n已收候选 {total} · 有处理记录 {total-missing-waiting} · 群内待补 {waiting} · 待核对 {missing}"
        listed={(row["chat"],row["message_id"]) for row in rows}
        for item in missed:
            if (item["chat"],item["mid"]) not in listed:
                if len(heading)>3000:
                    self.reply(message,heading)
                    heading="续表"
                label="群内待补" if item["status"]=="waiting" else "待核对"
                heading+=f"\n{item['code']} · {label} https://t.me/c/{str(item['chat'])[4:]}/{item['mid']}"
        if not rows:
            self.reply(message, heading + ("" if missed else "\n本营业日暂无待核对的预约。"))
            return
        lines = [heading]
        for row in rows:
            posted = _slot_time(datetime.fromtimestamp(row["posted"], MYT), day)
            line = f"#{row['id']} · {posted} · {row['group_code']} 群\n{self.review_reason(row)}"
            chat = str(row["chat"])
            if re.fullmatch(r"-100[1-9][0-9]*", chat):
                line += f"\nhttps://t.me/c/{chat[4:]}/{row['message_id']}"
            if sum(map(len, lines)) + len(lines) + len(line) > 3400:
                self.reply(message, "\n".join(lines))
                lines = [heading]
            lines.append(line)
        lines.append("核对并处理原单后，发 /review done 加核对单号。此操作只标记核对完成。")
        self.reply(message, "\n".join(lines))

    def show_overnight_orders(self, message):
        pages = self.board_pages(message, "ovnbook", "", 60)
        if not pages:
            return
        if hasattr(self.tg, "publish_board"):
            self.tg.publish_board("ovnbook", "", pages)
            return
        for page, keyboard in pages:
            try:
                self.tg.send(message["chat"]["id"], page, reply_to=message["message_id"],
                             reply_markup=keyboard)
            except (SendRejected, SendUncertain):
                log.warning("过夜订单表发送未确认。")
                return

    def show_overnight_calendar(self, message, code, today):
        if self.db.get_route(code) is None:
            self.reply(message, f"未找到工作编号 {code}。")
            return
        lines = [code]
        with self.db.read_snapshot():
            for offset in range(15):
                day = today + timedelta(days=offset)
                if self.db.overnight_roster_status(day).get(code) == "out":
                    continue
                booked = self.db.overnight_reference_slots(code, day) or self.db.overnight_slots_for_code(code, day)
                status = "book" if booked else "free"
                lines.append(f"{day.day}/{day.month} {status}")
        if len(lines) == 1:
            lines.append("已 OUT")
        self.reply(message, "\n".join(lines))

    def show_overnight_dates(self, message, args):
        now = self.now().astimezone(MYT)
        today = duty_day(now)
        if len(args) == 1 and valid_code(args[0]):
            self.show_overnight_calendar(message, args[0].upper(), today)
            return
        try:
            if len(args) != 1 or not re.fullmatch(_OVN_DATE, args[0]):
                raise ValueError
            day = _reference_day(args[0], today)
            if not 2 <= day.year <= 9998:
                raise ValueError
        except (ValueError, OverflowError):
            self.reply(message, "请发 /Ovndates 4/1 查当天名单，或 /Ovndates 251 查编号未来 15 天。")
            return
        probe = now if day == today else datetime.combine(day, time(11), MYT)
        with self.db.read_snapshot():
            base = self.db._db.execute("SELECT max(day) FROM duty_days WHERE day<=?", (day.isoformat(),)).fetchone()[0]
            basis = date.fromisoformat(base) if base else None
            if basis != day and day < today:
                basis = None
            rows = self.db.overnight_starts(probe, roster_day=basis, references=True) if basis else None
            planned = self.db.overnight_roster_status(day)
            tomorrow = self.db.overnight_roster_status(day+timedelta(days=1))
            begin = datetime.combine(day, time(3), MYT)
            entries = self.db._db.execute(f"""
                WITH slots(code, starts, confirmed) AS (
                    SELECT code, starts, 1 FROM pending_ovn_references WHERE day=?
                    UNION ALL
                    SELECT b.code, b.starts, b.state='sent' FROM bookings b
                    WHERE b.state IN {OCCUPIED} AND {IS_OVERNIGHT_BOOKING}
                      AND b.starts>=? AND b.starts<?
                )
                SELECT code, starts, max(confirmed), (
                    SELECT flags FROM duty_overnight o WHERE o.code=slots.code
                    AND o.day<=? AND o.flags<>'' ORDER BY o.day DESC LIMIT 1)
                FROM slots GROUP BY code, starts ORDER BY code, starts
                """, (day.isoformat(), _timestamp(begin), _timestamp(begin+timedelta(days=1)),
                      day.isoformat())).fetchall()
            booked = {r[0] for r in entries}
            unavailable = booked | {code for code, status in planned.items() if status == "out"}
            unavailable.update(code for code, status in tomorrow.items() if status == "out")
            if day == today:
                unavailable.update(self.db.mirror_waiting_codes(now))
            ready = [(code, flags) for code, flags, _ in rows or [] if code not in unavailable]
        heading = f"{day:%d/%m/%Y} · OVN Available"
        if basis is not None and basis != day:
            heading += "（预计）"
        booking_lines = []
        for code, group_rows in groupby(entries, itemgetter(0)):
            slots = list(group_rows)
            flags = slots[0][3] or ""
            times = []
            for _, stamp, confirmed, _ in slots:
                if stamp is None:
                    continue
                label = _slot_time(datetime.fromtimestamp(stamp, MYT), day)
                times.append(label if confirmed else label + "（待确认）")
            booking_lines.append(f"{flags} {code}👉{' / '.join(times) or '时间待补'}".lstrip())
        self.reply_grouped_codes(message, heading, ready, booking_lines=booking_lines,
                                 empty="名单待确认" if rows is None else "暂无")

    def show_dated_overnight(self, message, inquiry):
        now = self.now().astimezone(MYT)
        self.db.settle_overnight_holds(now)
        today = duty_day(now)
        try:
            day = _ovn_query_day(inquiry["day"], today)
            if day.year not in range(2,9999):
                raise ValueError("unsupported date")
        except (ValueError, OverflowError):
            self.reply(message, "请核对日期，按日/月填写，例如 4/1 或 4/1/2027。")
            return
        code = inquiry["code"].upper()
        if self.db.get_route(code) is None:
            self.reply(message, f"未找到工作编号 {code}。")
            return
        heading = f"{code} · {day:%d/%m/%Y} · OVN"
        probe = now if day == today else datetime.combine(day, time(11), MYT)
        with self.db.read_snapshot():
            slots = self.db.overnight_slots_for_code(code, day)
            references = self.db.overnight_reference_slots(code, day)
            out = self.db.overnight_roster_status(day).get(code) == "out"
            next_out = not out and self.db.overnight_roster_status(day+timedelta(days=1)).get(code) == "out"
            if out:
                lines = ["已 OUT。"]
            elif slots or references:
                lines = []
                for starts, ends, state in slots:
                    start = datetime.fromtimestamp(starts, MYT)
                    end = datetime.fromtimestamp(ends, MYT)
                    label = "已订过夜" if state == "sent" else "过夜已占位，待确认"
                    begin = ("次日 " if start.date() > day else "") + _slot_time(start, day)
                    finish = ("次日 " if end.date() > day else "") + _slot_time(end, day)
                    lines.append(f"{label} · {begin}–{finish}")
                known = {(a, (b-a)//60) for a, b, _ in slots}
                for stamp, minutes in references:
                    if (stamp, minutes) in known:
                        continue
                    details = []
                    if stamp is not None:
                        start = datetime.fromtimestamp(stamp, MYT)
                        details.append(("次日 " if start.date() > day else "") + _slot_time(start, day))
                    else:
                        details.append("开始时间待确认")
                    if minutes:
                        details.append(f"{minutes//60} 小时")
                    lines.append("预订群有 OVN 记录 · " + " · ".join(details))
            else:
                lines = ["暂无已登记的过夜单。"]
                if day >= today and not next_out:
                    roster = self.db.read_duty(day)
                    if roster is None:
                        lines.append("当天 Working List 尚未录入，能否接 OVN 待确认。")
                    elif code not in roster:
                        lines.append("当天未排班。")
                    else:
                        starts = self.db.overnight_starts(probe)
                        if starts is None:
                            lines.append("当天的过夜资格资料未齐，能否接 OVN 待确认。")
                        elif day == today and code in self.db.mirror_waiting_codes(now):
                            lines.append("Mirror 等待，能否接 OVN 待确认。")
                        else:
                            earliest = next((t for worker,_,t in starts if worker == code),None)
                            if earliest is None:
                                lines.append("按当前排班，没有可接的 8 小时 OVN 时段。")
                            else:
                                clock = datetime.fromtimestamp(earliest,MYT)
                                begin = ("次日 " if clock.date() > day else "") + _slot_time(clock, day)
                                lines.append(f"按当前排班可接 8 小时 OVN，最早 {begin} 开始。")
            if next_out:
                lines.append("跨到 OUT 当天，待确认。")
        self.reply(message, "\n".join([heading,*lines]))

    def show_overnight(self, message):
        self.show_board(message, "ovn")

    def ovn_booking_lines(self, now):
        day = duty_day(now)
        rows = self.db._db.execute("""SELECT DISTINCT code,starts FROM pending_ovn_references
            WHERE day=? AND (starts IS NULL OR minutes IS NULL OR starts+minutes*60>?)
            ORDER BY starts,code""", (day.isoformat(),_timestamp(now))).fetchall()
        return [f"{code}👉{_slot_time(datetime.fromtimestamp(stamp,MYT),day) if stamp is not None else '时间待补'}"
                for code,stamp in rows]

    def render_overnight(self, message):
        queried = self.now().astimezone(MYT)
        now = queried.replace(second=0, microsecond=0)
        with self.db.read_snapshot():
            booking_lines = self.ovn_booking_lines(now)
            rows = self.db.overnight_starts(now, references=True)
            booked = {r[0] for r in self.db._db.execute("SELECT DISTINCT code FROM pending_ovn_references WHERE day=?",
                                                        (duty_day(now).isoformat(),))}
            paid = self.db.untimed_room_dispatches(queried,paid_only=True)
            paid_codes = {r[0] for r in paid}
            booking_lines = [line for line in booking_lines if line.partition("👉")[0] not in paid_codes]
            booking_lines.extend(f"{code}👉{_PAID_OVN_WAIT}" for code,_ in paid)
            if rows is not None:
                rows = [r for r in rows if r[0] not in booked | paid_codes]
            waiting = self.db.mirror_waiting_codes(queried)
        if rows is None:
            reports = self.room_report_lines(duty_day(now))
            label = "\n".join(["OVN 资格待确认 · 编号群已报开工时间", *reports]) if reports else "今晚的完整上班名单或过夜资料尚未录入。"
            if booking_lines:
                self.reply_grouped_codes(message, "Ovn list", [], empty=label, booking_lines=booking_lines)
            else:
                self.reply(message, label)
            return
        self.reply_available_starts(message, "Ovn list", now, rows, waiting=waiting, booking_lines=booking_lines or None)

    def reply_available_starts(self, message, heading, now, rows, *, waiting=(), booking_lines=None):
        pending = self.db.waiting_room_arrivals(self.now() if heading in ("Now", "Ovn list") else now)
        pending_codes = {row[0] for row in pending}
        rows = [row for row in rows if row[0] not in pending_codes]
        current = _timestamp(now)
        ready = [(code, flags) for code, flags, start in rows if start == current and code not in waiting]
        later = [(code, flags or "", start) for code, flags, start in rows if start > current and code not in waiting]
        mirror = []
        for code, flags, start in rows:
            if code in waiting:
                if start > current:
                    clock = datetime.fromtimestamp(start, MYT)
                    when = _slot_time(clock, duty_day(now)).replace(".", ":")
                    code = f"{code}👉{when}（仍待确认）"
                mirror.append((code, flags))
        with self.db._lock:
            clarifying=self.db._db.execute("""SELECT DISTINCT q.code,o.flags FROM dispatch_questions q
                JOIN duty_members d ON d.code=q.code AND d.day=? LEFT JOIN duty_overnight o USING(day,code)
                WHERE q.done=0 AND q.posted<=? AND q.expires>? ORDER BY q.code""",
                (duty_day(now).isoformat(),current+59,current)).fetchall()
        holds = []
        early = []
        if heading=="Now":
            with self.db._lock:
                holds = self.db._db.execute("""SELECT b.code,o.flags,w.follow_up,w.answer_by,w.arrived FROM booking_waits w
                    JOIN bookings b ON b.id=w.booking_id JOIN duty_members d ON d.code=b.code AND d.day=?
                    JOIN routes r ON r.code=b.code AND r.target=w.chat
                    LEFT JOIN duty_overnight o ON o.day=d.day AND o.code=d.code
                    WHERE w.posted<=? ORDER BY w.follow_up,b.code""",(duty_day(now).isoformat(),current+59)).fetchall()
                early = self.db._db.execute("""SELECT q.code,q.scheduled,o.flags FROM early_bookings q
                    JOIN bookings b ON b.id=q.booking_id JOIN duty_members d ON d.day=q.day AND d.code=q.code
                    JOIN routes r ON r.code=q.code AND r.target=q.chat
                    LEFT JOIN duty_overnight o ON o.day=d.day AND o.code=d.code
                    WHERE q.day=? AND q.status='pending' AND b.state='sent' AND q.scheduled=b.starts
                    AND q.posted<=? AND q.expires>? ORDER BY q.scheduled,q.code""",
                    (duty_day(now).isoformat(),current+59,current)).fetchall()
            codes = {r["code"] for r in (*early,*holds)}
            mirror = [r for r in mirror if r[0].split("👉")[0] not in codes]
            pending = [r for r in pending if r[0] not in codes]
            ready = [r for r in ready if r[0] not in codes]
            later = [r for r in later if r[0] not in codes]
        untimed = self.db.untimed_room_dispatches(self.now()) if heading=="Now" else []
        held_codes={r[0] for r in untimed}
        ready=[r for r in ready if r[0] not in held_codes]
        later=[r for r in later if r[0] not in held_codes]
        paid = self.db.untimed_room_dispatches(self.now(), paid_only=True) if untimed else []
        paid_codes = {r[0] for r in paid}
        untimed = [r for r in untimed if r[0] not in paid_codes]
        mirror = [r for r in mirror if r[0].partition("👉")[0] not in paid_codes]
        self.reply_grouped_codes(message, heading, ready, later=later, mirror=mirror, clarifying=clarifying, untimed=untimed, paid=paid,
                                pending=pending, early=early, holds=holds, booking_lines=booking_lines)

    def reply_grouped_codes(self, message, heading, rows, *, untimed=(), paid=(), later=(), mirror=(), clarifying=(), pending=(), early=(), holds=(),
                            booking_lines=None, empty="暂无"):
        has_entries = any((rows, later, mirror, clarifying, pending, early, holds, untimed, paid))
        if not has_entries and booking_lines is None:
            self.reply(message, heading + "\n" + empty)
            return
        ranks = {"": 6, "🇲🇾": 0, "🇻🇳": 2, "🇹🇭": 3, "🇮🇩": 4, "🇱🇦": 5}
        pages = [heading]

        def flag_key(flags):
            return ranks.get(flags[:2], 1), flags

        def natural_key(code):
            return [int(part) if part.isdigit() else part for part in re.split(r"([0-9]+)", code)]

        def append(part, continuation):
            if len((pages[-1] + part).encode("utf-16-le")) > 7000:
                pages.append(heading + continuation)
            else:
                pages[-1] += part

        def append_groups(entries, section=""):
            groups = {}
            for code, flags in entries:
                groups.setdefault(flags or "", []).append(code)
            for flags in sorted(groups, key=flag_key):
                group_prefix = "\n" + (flags or "国旗未注明") + " "
                separator = group_prefix
                for code in sorted(groups[flags], key=natural_key):
                    append(separator + code, section + group_prefix + code)
                    separator = "/"

        append_groups(rows)
        for code, flags, start in sorted(later, key=lambda row: (row[2], flag_key(row[1]), natural_key(row[0]))):
            local = datetime.fromtimestamp(start, MYT)
            minute = f":{local.minute:02d}" if local.minute else ""
            clock = f"{local.hour % 12 or 12}{minute}{'am' if local.hour < 12 else 'pm'}"
            line = f"\n{flags or '国旗未注明'} {code}👉{clock}"
            append(line, line)
        if mirror:
            section = "\n\nMirror 等待"
            append(section, section)
            append_groups(mirror, section)
        if untimed:
            section = "\n\n已出单，时间待补"
            append(section, section)
            append_groups(untimed, section)
        if paid:
            section = "\n\n"+_PAID_OVN_WAIT
            append(section, section)
            append_groups(paid, section)
        if pending:
            section = "\n\n有单，待签到"
            append(section, section)
            append_groups(pending, section)
        for arrived, group_holds in groupby(sorted(holds,key=itemgetter(4)),key=itemgetter(4)):
            section = "\n\n顾客已到，等待签到" if arrived else "\n\n顾客未到，继续等"
            append(section,section)
            for code,flags,follow_up,answer_by,_ in group_holds:
                clock = datetime.fromtimestamp(answer_by or follow_up,MYT)
                label = _slot_time(clock,duty_day(clock)).replace(".",":")
                action = "等回复至" if answer_by else "跟进"
                line = f"\n{flags or '国旗未注明'} {code}👉{action} {label}"
                append(line,section+line)
        if early:
            section = "\n\n提前预约待确认"
            append(section,section)
            for code,stamp,flags in early:
                clock = datetime.fromtimestamp(stamp,MYT)
                label = _slot_time(clock,duty_day(clock)).replace(".",":")
                line = f"\n{flags or '国旗未注明'} {code}👉{label}"
                append(line,section+line)
        if clarifying:
            section="\n\n外出待确认"
            append(section,section)
            append_groups(clarifying,section)
        if booking_lines is not None:
            if not has_entries:
                append("\n" + empty, "")
            section = "\n\nOvn Booking wait confirm" if heading == "Ovn list" else "\n\nOVN Booking"
            append(section, "")
            for line in booking_lines or ["暂无"]:
                append("\n" + line, section + "\n" + line)
        for page in pages:
            self.reply(message, page)

    @staticmethod
    def author(message):
        sender_chat = message.get("sender_chat")
        if sender_chat:
            return sender_chat.get("id"), True
        return message.get("from", {}).get("id"), False

    def bind_morning(self, message):
        post = message.get("reply_to_message") or {}
        chat = message["chat"]["id"]
        sender, as_chat = self.author(post)
        if post.get("chat", {}).get("id") != chat:
            self.reply(message, "请在发早班名单的群里，直接回复一条原名单并发送 /rosterfeed。")
            return
        # Keep the original author's metadata for compatibility with older databases.
        self.db.set_roster_feed(chat, sender or 0, as_chat)
        self.observe_morning(post)
        day = self.db.roster_post_day(chat, post["date"], post["message_id"])
        codes = self.db.read_duty(day) if day else None
        suffix = (f"{day:%d/%m} 名单已登记，共 {len(codes)} 个当班编号。"
                  if codes is not None else "可在有本机器人的群里用 /now 查看当天名单是否已就绪。")
        self.reply(message, "已绑定本群为早班名单群，群里任何人发布的名单都会识别。" + suffix)

    def record_work_reply(self, message, args):
        original = message.get("reply_to_message") or {}
        chat = message["chat"]["id"]
        mid = original.get("message_id")
        posted = original.get("date")
        if (args or original.get("chat", {}).get("id") != chat or type(mid) is not int
                or not 0 < mid < message["message_id"] or type(posted) is not int or posted <= 0
                or not _direct_worker_author(original)):
            self.reply(message, "请直接回复本工作群的普通预约原消息，只发 /record。")
            return
        text = original.get("text") or ""
        line = _ordinary_work_line(text, posted=posted)
        try:
            order = parse_order(line, datetime.fromtimestamp(posted, MYT)) if line and not _NONBOOKING.search(text) else None
        except OrderError as error:
            self.reply(message, str(error))
            return
        if order is None or order.overnight or self.db.get_route(order.code) != chat:
            self.reply(message, "这条原消息未识别为本工作编号的普通预约。")
            return
        result = self.db.reserve(chat, mid, order.code, order.start, order.minutes, order.amount, work_confirmed=True)
        row = result.booking
        if result.status in ("new", "matched", "duplicate") and row.state == "sent":
            self.reply(message, f"已登记 #{row.id} · {row.code} · {interval(row)}。")
        elif result.status == "conflict":
            self.reply(message, f"{order.code} 的这个时段已有预约，未新增。")
        else:
            self.reply(message, "这条原消息未新增预约。")

    def explain_work_code(self, message, code, action):
        bound = "/".join(self.db.work_codes(message["chat"]["id"]))
        self.reply(message, f"The original booking is for {code}. This group is linked to {bound}. {action}")

    def cancel_work_order(self, message):
        target = message.get("reply_to_message")
        if not _direct_worker_author(message, allow_quote=True):
            return
        if not target:
            if message.get("date") and not message.get("quote"):
                self.db.cancel_pending_room_arrival(message)
            return
        chat = message["chat"]["id"]
        mid = target.get("message_id")
        if not self.db.is_destination(chat):
            return
        unknown = "I could not match this to a booking in this group. No time slot was released. Reply directly to the original booking. If it was just recorded, try again shortly."
        if (target.get("chat", {}).get("id") != chat or type(mid) is not int or mid <= 0
                or mid >= message["message_id"] or target.get("is_automatic_forward")
                or (any(key.startswith("forward_") for key in target)
                    and (source_topic(target) != source_topic(message)
                         or not self.db.mirror_copy(chat,mid,source_topic(message))))):
            self.reply(message, unknown)
            return
        order = _quoted_work_order(message, target)
        result = self.db.cancel_work_reply(chat, message["message_id"], mid, quoted_order=order)
        if result.status in {"unbooked", "unbooked_overlap"}:
            slot = _slot_range(order.start, order.start + timedelta(minutes=order.minutes or 60), duty_day(order.start))
            note = " Another booking still holds this time slot." if result.status == "unbooked_overlap" else ""
            self.reply(message, f"Cancellation noted. This booking for {order.code} did not hold {slot}.{note}")
        elif result.status == "wrong_code":
            self.explain_work_code(message, order.code, "No booking was recorded from that message. This CC did not release any other booking.")
        elif result.status == "unmatched":
            self.reply(message, unknown)
        elif result.status == "cancelled_outcall":
            self.reply(message, "Outcall cancelled. The time held for travel has been released.")
        elif result.status == "cancelled_pending":
            self.reply(message, "The extension was cancelled before it started.")
        elif result.status == "cancelled_room":
            self.reply(message, "The booking awaiting check-in has been cancelled.")
        elif result.status == "inactive":
            self.reply(message, f"Booking #{result.booking.id} for {result.booking.code} no longer holds a time slot.")
        elif result.status in ("cancelled", "partial"):
            booking = result.booking
            note = " The other codes on this booking are still reserved." if result.status == "partial" else ""
            self.reply(message, f"Booking #{booking.id} for {booking.code} has been cancelled. Time released: {interval(booking)}.{note}")

    def observe_outcall(self, message, text, *, edited=False):
        dispatch_text = text or (message.get("caption") or "").strip()
        package = _immediate_package(dispatch_text)
        if package and not edited and not message.get("edit_date") and _direct_worker_author(message):
            hours = int(package["hours"])
            sessions = package.groupdict().get("sessions")
            service = f"Outcall {hours}H" + (f"{sessions}S" if sessions else "") + f"；{package['venue'].strip()}"
            return self.db.queue_outcall(message["chat"]["id"], message["message_id"],
                                         source_topic(message) or 0, message["date"], package["code"],
                                         hours * 60, int(package["base"]), int(package["fee"]),
                                         send_now=True, service=service)
        if text.lower().startswith("send now") and _direct_worker_author(message):
            dispatch = _long_dispatch(text)
            if dispatch:
                code, base, fee = dispatch
                return self.db.queue_outcall(message["chat"]["id"], message["message_id"],
                                             source_topic(message) or 0, message["date"],
                                             code, 1440, base, fee, send_now=True)
        if edited or message.get("edit_date"):
            return False
        detail = _OUTCALL_NOTE.fullmatch(text)
        depart = _OUTCALL_DEPART.fullmatch(text)
        lobby = _OUTCALL_LOBBY.fullmatch(text)
        checkin = _WORK_CHECK_IN.fullmatch(text) or _NUMBERED_IN.fullmatch(text)
        if not (detail or depart or lobby or checkin) or not _direct_worker_author(message, allow_quote=True):
            return False
        chat, mid, posted = message["chat"]["id"], message["message_id"], message["date"]
        if not self.db.is_destination(chat):
            return False
        topic = source_topic(message) or 0
        if detail:
            return self.db.queue_outcall(chat,mid,topic,posted,detail["code"],
                                         int(Decimal(detail["h"])*60),int(detail["base"]),int(detail["fee"] or 0))
        stamp = None
        if lobby:
            clock = _resume_clock(lobby["clock"], duty_day(datetime.fromtimestamp(posted, MYT)))
            if clock is None:
                return False
            stamp = _timestamp(clock)
        reply = message.get("reply_to_message") or {}
        reply_mid = reply.get("message_id") if reply.get("chat", {}).get("id") == chat else None
        event = "depart" if depart else "lobby" if lobby else "in"
        numbered = _NUMBERED_IN.fullmatch(text)
        result = self.db.outcall_event(chat,mid,topic,posted,event,reply_mid=reply_mid,lobby=stamp,
                                       sender=message["from"]["id"],job=numbered["job"] if numbered else None)
        if result.status == "ambiguous":
            if checkin:
                self.review_unhandled_work_signal(message)
            self.reply(message, "Several bookings are awaiting confirmation in this group. Reply directly to the original booking you mean.")
        elif result.status == "source_conflict":
            if checkin:
                self.review_unhandled_work_signal(message)
            self.reply(message, "This outcall already has a different booking on record. Please ask the person in charge to check it.")

        return result.status != "unmatched"

    def observe_extension(self, message, text):
        declaration = _WORK_EXTEND.fullmatch(text)
        if not declaration and not (_WORK_CHECK_IN.fullmatch(text) or _NUMBERED_IN.fullmatch(text)):
            return False
        chat = message["chat"]["id"]
        if (message.get("edit_date") or not _direct_worker_author(message, allow_quote=True)
                or not self.db.is_destination(chat)):
            return False
        mid, topic, posted = message["message_id"], source_topic(message) or 0, message["date"]
        if declaration:
            try:
                minutes = duration_minutes(declaration)
            except OrderError as error:
                self.reply(message, error.english)
                return True
            status = self.db.queue_extension(chat, mid, topic, posted, minutes, declaration["amount"] or "")
            if status == "ambiguous":
                self.reply(message, "This group is linked to multiple codes. Record the extension in the work group for that code.")
            return True
        reply = message.get("reply_to_message") or {}
        reply_mid = reply.get("message_id") if reply.get("chat", {}).get("id") == chat else None
        numbered = _NUMBERED_IN.fullmatch(text)
        result = self.db.start_extension(chat, mid, topic, posted, reply_mid, sender=message["from"]["id"],
                                         job=numbered["job"] if numbered else None)
        if result.status == "ambiguous":
            self.review_unhandled_work_signal(message)
            self.reply(message, "Several extensions are waiting to start. Reply “in” to the original extension message you mean.")
        elif result.status in ("started", "conflict"):
            booking = result.booking
            self.reply(message, f"Extension recorded for {booking.code} · {interval(booking)}.")
        return result.status != "unmatched"

    def observe_joint_outcall(self, message, *, edited=False):
        text = (message.get("text") or message.get("caption") or "").strip()
        if not message.get("date") or not group(message):
            return
        original = message.get("reply_to_message") or {}
        cancel = text.casefold() in {"cc","取消"}
        labelled = _JOINT_HOURS.fullmatch(text)
        detail = labelled or _JOINT_DURATION.fullmatch(text)
        package = "\n" in text and len(text)<=1300 and _FIELD_TERM.search(unicodedata.normalize("NFKC", text))
        if not (edited or package or "outcall" in text.lower() or re.search(r"\boc\b",text,_FLAGS) or (original and (detail or cancel))):
            return
        chat = message["chat"]["id"]
        source = self.db.is_ovn_source(chat,source_topic(message))
        authentic = _sp_original if source else _direct_worker_author
        if not authentic(message):
            return
        if original and (cancel or detail):
            if (original.get("chat",{}).get("id")!=chat or source_topic(original)!=source_topic(message)
                    or not authentic(original) or not 0 < original.get("message_id",0)<message["message_id"]):
                return
            order = _joint_outcall(original.get("text") or original.get("caption") or "",original.get("date"))
            if order:
                if detail:
                    if not labelled and not _crosses_duty_close(order.start,int(detail[1])):
                        return
                    order = JointOutcall(order.start,order.shares,order.fee,int(detail[1]),order.venue,order.sessions)
                anchor = dict(original,chat=message["chat"],edit_date=message.get("edit_date") or message["date"])
                self.db.joint_outcall_note(anchor,order,source=source,cancelled=cancel,detail=bool(detail))
            return
        order = _joint_outcall(text,message["date"])
        if order or edited:
            self.db.joint_outcall_note(message,order,source=source)

    def observe_sp_overnight(self, message, *, edited=False):
        if not self.owner or not group(message) or not _sp_original(message):
            return
        text = (message.get("text") or message.get("caption") or "").strip()
        edited = edited or bool(message.get("edit_date"))
        cancelled = not edited and text.lower() in ("cc", "取消") and bool(message.get("reply_to_message"))
        if not edited and not cancelled and not (_OVN_MARKER.search(text) or _LONG_TERM_LINE.search(text) or _ROOM_PACKAGE.search(text)
                                                 or _RECEIPT_ARRIVAL.match(text)):
            return
        chat = message["chat"]
        topic = source_topic(message)
        if not self.db.is_ovn_source(chat["id"], topic) or not message.get("date"):
            return
        if cancelled:
            original = message["reply_to_message"]
            mid = original.get("message_id")
            if (original.get("chat", {}).get("id") == chat["id"] and source_topic(original) == topic
                    and type(mid) is int and 0 < mid < message["message_id"] and _sp_original(original)):
                body = (original.get("text") or original.get("caption") or "").strip()
                verified = bool(original.get("date") and _sp_overnight_order(original, body))
                self.db.revoke_sp_overnight(chat["id"], topic, mid, verified_original=verified)
            return
        order = _sp_overnight_order(message, text)
        if order or edited:
            self.db.observe_sp_overnight(chat["id"], message["message_id"], topic,
                                         message.get("edit_date") or message["date"],
                                         _sp_source_title(chat.get("title") or ""), order, edited=edited)

    def review_wrong_room_order(self, message, text):
        """Record a fully parsed order for another bound worker, without assigning the job."""
        posted = message.get("date")
        if (type(posted) is not int or posted <= 0 or not _direct_worker_author(message)
                or not text or text.startswith("/") or _NONBOOKING.search(text)):
            return
        sent = datetime.fromtimestamp(posted, MYT)
        if re.search(r"\b(?:ovn|overnight|oc|outcall)\b", text, _FLAGS):
            if text.splitlines()[0].strip().casefold() in {"cc", "no", "off", "hold", "out", "取消", "放工"}:
                return
            order = _sp_overnight_order(message, text)
            if not isinstance(order, (Order, WorkOvernight)):
                return  # A two-worker order can legitimately appear in either room.
        else:
            line = _ordinary_work_line(text, allow_source=False)
            if line is None:
                return
            try:
                order = parse_order(line, sent)
            except OrderError:
                return
            if not order or Decimal(order.amount) <= 0:
                return
        chat = message["chat"]["id"]
        target = self.db.get_route(order.code)
        if target is None or target == chat:
            return
        codes = self.db.work_codes(chat)
        if (len(codes) == 1 and not self.db.is_ovn_source(chat, source_topic(message))
                and not self.db.is_roster_feed(chat)):
            self.db.flag_order_review(chat, message["message_id"], posted, codes[0], order.code,
                                      topic=source_topic(message))
            return True

    def review_unbooked_work_order(self, message, text, reason):
        """Keep one review case for an addressed ordinary order with no booking anchor."""
        text = text or (message.get("caption") or "").strip()
        posted = message.get("date")
        if (type(posted) is not int or posted <= 0 or message.get("edit_date")
                or not _direct_worker_author(message) or _NONBOOKING.search(text)
                or re.search(r"(?m)^\s*/|→|改[时時]|改\s*\d|改[为為]|延至|延到|推[遲迟]到|"
                             r"对账|對帳|结账|結帳|价目|價目|收支|報價|"
                             r"\b(?:cc|reschedule|retime|chg|change[ds]?|moved?|can|could|is there|"
                             r"how much|price list|roster|total|translation|overnight|ovn|outcall)\b", text, _FLAGS)):
            return
        # Only the author's own header is evidence. Extra lines can contain room details,
        # questions, a second order, or payment notes; they must not become bookings here.
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return
        tail = lines[1:]
        first = _ordinary_work_line(lines[0], allow_source=False)
        if tail and re.fullmatch(_WORK_PRICE_FIELD, tail[0], _FLAGS):
            first = _ordinary_work_line(lines[0] + " " + tail[0], allow_source=False)
            tail = tail[1:]
        elif tail and not _HEADER.fullmatch(first):
            # The source can precede a native order on its own short line.
            first = _ordinary_work_line("\n".join(lines[:2]))
            tail = tail[1:]
        header = _HEADER.fullmatch(first) if first else None
        if not header:
            return
        body = _BODY.match(header["body"])
        if (not body or not (body["ampm"] or body["minute"]) or Decimal(body["amount"].replace(",", "")) <= 0
                or (body.end() < len(header["body"]) and not header["body"][body.end()].isspace())):
            return
        for extra in tail:
            other = _HEADER.fullmatch(_ordinary_work_line(extra, allow_source=False))
            if other and _LOOKS_LIKE_ORDER.match(other["body"]):
                return  # A batch or list is not one addressable original.
        chat, mid = message["chat"]["id"], message["message_id"]
        code = header["code"].upper()
        if (self.db.work_codes(chat) != [code] or self.db.is_ovn_source(chat, source_topic(message))
                or self.db.is_roster_feed(chat) or self.db.has_work_confirmation(chat, mid)
                or self.db.lookup(chat, mid)):
            return
        self.db.flag_unbooked_review(chat, mid, posted, code, reason, topic=source_topic(message))
        return True

    def observe_mirror(self, message, text):
        offer = _mirror_offer(message, text)
        if offer:
            return self.db.register_mirror_offer(message, offer)
        if not _direct_worker_author(message, allow_quote=True) or not message.get("date"):
            return False
        if _MIRROR_QUESTION.fullmatch(text):
            self.db.record_mirror_question(message)
            return False  # Keep the existing translation path for the question.
        if _MIRROR_RETURN.fullmatch(text) and not message.get("quote"):
            return self.db.record_mirror_return(message)
        body = text or ((message.get("caption") or "").strip() if message.get("photo") else "")
        checkin = re.sub(r"[ \t]+(?:#bank|#b|#?cash)$", "", body, flags=_FLAGS)
        numbered = _numbered_checkin(body)
        priced = re.fullmatch(r"in[ \t]+(?:rm[ \t]*([1-9]\d{0,5})|([1-9]\d{2,5}))", checkin, _FLAGS)
        short_no = bool(_MIRROR_NO.fullmatch(text))
        decline = short_no or bool(_MIRROR_DECLINE.fullmatch(text))
        cancel = text.casefold() in {"cc", "取消"} and bool(message.get("reply_to_message"))
        if not (numbered or priced or checkin.casefold()=="in" or decline or cancel):
            return False
        amount = numbered["amount"] if numbered else (priced[1] or priced[2]) if priced else None
        payment_reply = not message.get("quote") and bool(amount) and _mirror_payment_reply(
            message.get("reply_to_message"), self.username, message["from"]["id"])
        result = self.db.mirror_response(message, decline=decline, cancel=cancel, amount=amount,
                                         job=numbered["job"] if numbered else None, payment_reply=payment_reply, short_no=short_no)
        if result == "possible_return":
            return result  # Let regular bookings, extensions and outcalls match this check-in first.
        if result == "review":
            chat = message["chat"]["id"]
            codes = self.db.work_codes(chat)
            if len(codes) == 1:
                self.db.flag_checkin_review(message, codes[0], body)
        elif result == "ambiguous" and (numbered or priced or checkin.casefold() == "in"):
            codes = self.db.work_codes(message["chat"]["id"])
            if len(codes) == 1:
                self.db.flag_checkin_review(message, codes[0], body)
        return result != "unmatched"

    def review_unhandled_work_signal(self, message):
        """Escalate a recognizable business signal only after all ordinary handlers have had their turn."""
        posted = message.get("date")
        if type(posted) is not int or posted <= 0 or not _direct_worker_author(message, allow_quote=True):
            return
        text = (message.get("text") or (message.get("caption") if message.get("photo") else "") or "").strip()
        if _LONG_TERM_LINE.search(text) and len(text) <= 1300 and not _NONBOOKING.search(text):
            first = text.splitlines()[0].strip().upper()
            chat = message["chat"]["id"]
            if (self.db.work_codes(chat) == [first] and not message.get("quote")
                    and not self.db.is_ovn_source(chat, source_topic(message)) and not self.db.is_roster_feed(chat)):
                self.db.flag_unbooked_review(chat, message["message_id"], posted, first, "unparsed", topic=source_topic(message))
                return
        if not text or len(text) > 200 or _REVIEW_QUESTION.search(text):
            return
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if any(not _is_work_order_note(line) and line.casefold() != "cash desk" for line in lines[1:]):
            return
        text = lines[0]
        booking = _MISSING_BOOKING_PRICE.fullmatch(text) or _EXPLICIT_BOOKING.fullmatch(text)
        if _NUMBERED_IN.fullmatch(text) or _REVIEW_CHECKIN.fullmatch(text) or text.casefold() == "in":
            reason = "checkin"
        elif _REVIEW_SHIFT.match(text):
            reason = "shift"
        elif booking:
            reason = "unparsed"
        else:
            return
        chat, mid = message["chat"]["id"], message["message_id"]
        topic = source_topic(message)
        codes = self.db.work_codes(chat)
        if (len(codes) != 1 or (booking and booking["code"].upper() != codes[0])
                or self.db.is_ovn_source(chat, topic) or self.db.is_roster_feed(chat)):
            return
        if reason != "checkin" and message.get("quote"):
            return
        if reason == "shift" and parse_work_resume(text, posted):
            # A parsed resume can be intentionally ignored when replaying an older or duplicate update.
            return
        if reason == "checkin":
            self.db.flag_checkin_review(message, codes[0], text)
        else:
            self.db.flag_unbooked_review(chat, mid, posted, codes[0], reason, topic=topic)

    def personal_checkin_feedback(self, message, text, code):
        """Learn only from the same person's native reply to their own prior signal."""
        reply = message.get("reply_to_message") or {}
        explicit = text.casefold() in {"是签到", "是簽到", "confirm in"}
        checkout = _NUMBERED_OUT.fullmatch(text)
        if not (explicit or checkout or text.casefold() == "in"):
            return False
        if (not _direct_worker_author(reply) or reply["from"]["id"] != message["from"]["id"]
                or reply.get("chat", {}).get("id") != message["chat"]["id"] or source_topic(reply) != source_topic(message)
                or message.get("quote") or reply.get("edit_date") or not 0 < reply.get("message_id", 0) < message["message_id"]):
            return False
        age = message["date"] - reply.get("date", 0)
        if not 0 <= age <= (86400 if checkout else 900):
            return False
        candidate = _personal_checkin(reply.get("text") or (reply.get("caption") if reply.get("photo") else "") or "")
        if candidate is None:
            return False
        phrase, signal = candidate
        if checkout:
            matched = _NUMBERED_IN.fullmatch(signal)
            if not (matched and matched["amount"] and checkout["amount"] == matched["amount"] and checkout["job"] == matched["job"]):
                return False
        verified = self.db.verify_personal_checkin(message, reply, code, phrase, signal,
                                                  checkout=bool(checkout), explicit=explicit)
        if verified is None or checkout:
            return False
        # Telegram omits nested replies. Restore the original order's message ID
        # from the prompt so an explicit confirmation uses that booking and clock.
        source = {**reply, "text": signal}
        if verified["reference"] and not source.get("reply_to_message"):
            anchor = {"chat": reply["chat"], "message_id": verified["reference"]}
            if reply.get("is_topic_message"):
                anchor.update(is_topic_message=True, message_thread_id=reply["message_thread_id"])
            source["reply_to_message"] = anchor
        if not self._apply_work_order(source, edited=False):
            self.review_unhandled_work_signal(source)
        self.reply(message, f"I saved “{phrase}” as your check-in phrase in this group and used your original message time for this check-in.")
        return True

    def observe_work_order(self, message, *, edited=False):
        if not self.owner or not group(message):
            return False
        if (not edited and (message.get("text") or "").strip().lower() in ("/replay", f"/replay@{self.username}")
                and _direct_worker_author(message) and message["from"]["id"] in (self.owner, self.report_user_id)):
            original = message.get("reply_to_message") or {}
            if (original.get("chat", {}).get("id") == message["chat"]["id"]
                    and source_topic(original) == source_topic(message)
                    and 0 < original.get("message_id", 0) < message["message_id"]
                    and self.db.is_destination(message["chat"]["id"])):
                self.db.track_order_input(original)
                body = (original.get("text") or original.get("caption") or "").strip()
                change = _MIRROR_CHANGE.fullmatch(body)
                if change:
                    matched = self.db.replay_mirror_change(original,int(change[1]))
                    print(f"Mirror overnight original amendment replay matched={bool(matched)}",flush=True)
                    return True
                if _DRIVER_COLLECTION.fullmatch(body) and _direct_worker_author(original):
                    accepted = self.db.context_dispatch(original,create=True)
                    print(f"Native overnight order replay mid={original['message_id']} accepted={accepted}", flush=True)
                    return True
                matched = self.db.record_group_checkin(original, original.get("text") or original.get("caption") or "")
                print(f"OVN native payment replay matched={bool(matched)}", flush=True)
            return True
        if self.db.room_number_exchange(message):
            return True
        self.db.track_order_input(message)
        decision = self.db.observe_overnight_reference(message, edited=edited, username=self.username)
        if decision:
            target, answer = decision
            if answer:
                self.reply(dict(message,message_id=target),answer)
            return True
        if _OVN_QUESTION.fullmatch((message.get("text") or "").strip()):
            return False
        if edited and message.get("edit_date"):
            with self.db._write() as db:
                identity = message["chat"]["id"],message["message_id"],message["edit_date"]
                db.execute("DELETE FROM shift_translation_jobs WHERE chat=? AND mid=? AND version<?",identity)
                db.execute("UPDATE shift_clarifications SET done=1 WHERE chat=? AND mid=? AND posted<? AND done=0",identity)
        body = (message.get("text") or (message.get("caption") if message.get("photo") else "") or "").strip()
        signal = _canonical_work_checkin(body)
        report = _historical_work_signal(body)
        if report:
            signal, minutes = report
            if minutes and signal.startswith("in"):
                message = {**message, "_work_minutes": minutes}
        personal = _personal_checkin(body) if signal is None else None
        feedback = message.get("reply_to_message") and (
            body.casefold() in {"in", "是签到", "是簽到", "confirm in"} or _NUMBERED_OUT.fullmatch(body))
        code = None
        numeric = _NUMERIC_WORK_START.fullmatch(_checkin_text(body)) if self.db.numeric_checkin_scopes else None
        if signal is not None or personal or feedback or numeric:
            chat = message["chat"]["id"]
            codes = self.db.work_codes(chat)
            if (not edited and not message.get("edit_date") and message.get("date")
                    and _direct_worker_author(message, allow_quote=True) and len(codes) == 1
                    and not self.db.is_ovn_source(chat, source_topic(message)) and not self.db.is_roster_feed(chat)):
                code = codes[0]
                if numeric and (code, chat, message["from"]["id"]) in self.db.numeric_checkin_scopes:
                    signal = f"in{numeric[1]}/{numeric[2]}"
                if feedback and self.personal_checkin_feedback(message, body, code):
                    return True
                if personal and self.db.checkin_alias_known(chat, code, message["from"]["id"], *personal, message["message_id"]):
                    signal = personal[1]
            elif signal is not None:
                return False
        if signal is not None:
            message = {**message, "text": signal}
        observed = self._apply_work_order(message, edited=edited)
        if not observed and not edited and not message.get("edit_date"):
            self.review_unhandled_work_signal(message)
            if code and personal and signal is None:
                self.db.note_possible_checkin(message, code, *personal)
        if not observed:
            self.db.enqueue_shift_translation(message)
        return observed

    @staticmethod
    def _ordinary_fields_complete(line):
        fields = _HEADER.fullmatch(line)
        return fields and _BODY.fullmatch(fields["body"])

    def observe_booking_revision(self, message, edited):
        text = (message.get("text") or message.get("caption") or "").strip()
        target = message.get("reply_to_message") or {}
        itemized_reply = bool(target and _ARRIVAL_PACKAGE.match(text) and self.db.is_destination(message["chat"]["id"]))
        reply = bool(target and (_CHANGE_PREFIX.match(text) or itemized_reply))
        if not (edited or reply) or not message.get("date"):
            return False
        chat = message["chat"]["id"]
        source = self.db.is_source(chat, source_topic(message))
        if not (source or self.db.is_destination(chat)) or not (
                _sp_original(message) if source else _direct_worker_author(message, allow_quote=True)):
            return False
        if reply:
            if (target.get("chat",{}).get("id") != chat or source_topic(target) != source_topic(message)
                    or target.get("is_automatic_forward") or any(k.startswith("forward_") for k in target)
                    or not 0 < target.get("message_id",0) < message["message_id"]):
                return False
            if _retime_clock(message) is not None and not edited:
                return False  # Time-only replies already move linked bookings together.
        ref = target["message_id"] if reply else message["message_id"]
        result = self.db.revise_booking(message,ref,reply=reply)
        if result.status == "unmatched":
            return False
        if result.status == "cancelled":
            self.reply(message,f"Booking #{result.booking.id} for {result.booking.code} was cancelled based on the edited message.")
        elif result.status == "revised":
            item = result.booking
            price = f"RM{item.amount}" if item.amount else "amount pending"
            self.reply(message,f"Booking updated: #{item.id} · {item.code} · {_slot_range(item.start,item.end,duty_day(item.start))} · {price}")
        elif result.status == "unclear":
            self.reply(message,"I could not verify the edited booking. Please check the code, start time, duration and amount in the original message. The original time is still reserved.")
        elif result.status == "conflict":
            self.reply(message,"The new time overlaps an existing reservation. The original time is still reserved. Please check the new time.")
        elif result.status == "inactive":
            self.reply(message,"Please check whether this booking has started, ended or been cancelled, and confirm the new time. The original booking is still on record.")
        return True

    def _apply_work_order(self, message, *, edited):
        body = (message.get("text") or "").strip()
        choice = body.casefold()
        if (choice in {"new","cc"} and not edited and not message.get("edit_date") and message.get("date")
                and _direct_worker_author(message,allow_quote=True) and self.db.is_destination(message["chat"]["id"])):
            answer = self.db.overlap_answer(message, choice)
            if answer is not None:
                if answer:
                    self.reply(message, answer)
                return True
        if not edited and not message.get("edit_date"):
            if self.db.scheduled_arrival(message):
                if self.db.is_destination(message["chat"]["id"]):
                    self.db.note_ordinary_arrival(message,message["reply_to_message"])
                return True
            if choice in {"cc","取消"} and _direct_worker_author(message,allow_quote=True):
                reference = (message.get("reply_to_message") or {}).get("message_id")
                if reference and self.db.mirror_copy(message["chat"]["id"],reference,source_topic(message)):
                    if self.observe_mirror(message,body):
                        return True
        if not edited and message.get("date"):
            change = _MIRROR_CHANGE.fullmatch(body)
            if change and self.db.change_mirror_hours(message, int(change[1])):
                return True
        if (not edited and not message.get("edit_date") and message.get("date") and body.isdecimal()
                and re.fullmatch(r"[1-9]\d{0,5}",body) and _direct_worker_author(message)
                and self.db.note_mirror_price(message,body)):
            return True
        if not edited and _direct_worker_author(message, allow_quote=True) and self.db.is_destination(message["chat"]["id"]):
            receipt = (message.get("text") or message.get("caption") or "").strip()
            if self.db.record_group_checkin(message, receipt):
                return True
            if not _NONBOOKING.search(receipt):
                order = _receipt_overnight([line.strip() for line in receipt.splitlines() if line.strip()],
                                           datetime.fromtimestamp(message["date"], MYT))
                if order:
                    self.record_work_overnight(message, order)
                    return True
        if self.db.context_dispatch(message):
            return True
        if self.db.room_wait_update(message,body):
            return True
        if not edited:
            if re.match(r"^(?:可以(?:接)?|能接)[，,、 ]*(?:接完|做完)[这這]",body):
                self.db.answer_early_booking(message,"可以")
            elif self.db.answer_early_booking(message,body):
                return True
        if not edited and message.get("date"):
            receipt = message.get("text") or message.get("caption") or ""
            if self.db.record_named_checkin(message, receipt):
                return True
        if not edited and self.db.dispatch_question(message, (message.get("text") or message.get("caption") or "").strip()):
            return True
        if self.observe_booking_revision(message, edited):
            return True
        self.observe_joint_outcall(message, edited=edited)
        self.observe_sp_overnight(message, edited=edited)
        chat, mid = message["chat"]["id"], message["message_id"]
        text = (message.get("text") or "").strip()
        if message.get("date") and _direct_worker_author(message):
            report = _room_shift_report(text, message["date"])
            if report and not self.db.is_roster_feed(chat) and not self.db.is_ovn_source(chat, source_topic(message)):
                day, until, day_off = report
                if self.db.record_work_resume(chat, mid, message["date"], message.get("edit_date") or message["date"],
                                              until, report_day=day, day_off=day_off,
                                              review_reference=_shift_review_reference(message, self.owner)):
                    return True
        if not edited and not message.get("edit_date") and self.db.room_delay(message, text):
            return True
        if not edited and self.db.shift_dialogue(message):
            return True
        if (not edited and not message.get("edit_date") and message.get("date")
                and _direct_worker_author(message, allow_quote=True)):
            if not message.get("quote"):
                if self.db.follow_arrival_mirror(message, text):
                    return True
                self.db.acknowledge_mirror(message, text)
            if self.db.short_mirror_followup(message, text):
                return True
            trial = re.fullmatch(r"(?:(?P<h>\d{1,2})(?:[.:](?P<m>\d{2}))?\s*(?P<p>am|pm|点|點)(?:那单|那單)?\s*)?(?:cc|取消)", text, _FLAGS)
            if trial:
                hours = None
                if trial["h"] is not None:
                    h, m = int(trial["h"]), int(trial["m"] or 0)
                    if not 1 <= h <= 12 or m >= 60:
                        return False
                    periods = {"am": (0,), "pm": (12,)}.get(trial["p"].lower(), (0,12))
                    hours = {time(h%12+offset,m) for offset in periods}
                case = self.db.trial_cancel(message, hours)
                if case:
                    case_id, code, slots = case
                    buttons = [[{"text": f"取消 #{i} · {_slot_time(datetime.fromtimestamp(a,MYT),duty_day(datetime.fromtimestamp(message['date'],MYT)))}",
                                 "callback_data": f"cc:{case_id}:{i}"}] for i,a,b in slots[:30]]
                    buttons.append([{"text": "全部保留", "callback_data": f"cc:{case_id}:0"}])
                    link = f"\nhttps://t.me/c/{str(chat)[4:]}/{mid}" if str(chat).startswith("-100") else ""
                    self.tg.send(self.owner, f"{code} 群收到「{text}」。已保留占位，请核对原消息。{link}",
                                 reply_markup={"inline_keyboard": buttons})
        mirror = None if edited or message.get("edit_date") else self.observe_mirror(message, text)
        if mirror and mirror != "possible_return":
            return True
        if text.lower() in ("cc", "取消") or _addressed_cancel_reply(message):
            if not edited and not message.get("edit_date"):
                self.cancel_work_order(message)
            return True
        if (not edited and not message.get("edit_date") and not message.get("reply_to_message")
                and re.fullmatch(r"[1-9]\d{1,5}", text) and _direct_worker_author(message)
                and self.db.is_destination(chat)):
            if self.db.note_arrival_price(message, text):
                return True
        local_order = None
        body = (text or message.get("caption") or "").strip()
        menu = _menu_booking(body,message.get("date"))
        if menu and _direct_worker_author(message) and not edited:
            if self.db.is_source(chat,source_topic(message)):
                self.db.reserve(chat,mid,menu.code,menu.start,self.db.get_default(menu.code) or 60,"",
                                topic=source_topic(message),record_only=True,posted=message["date"])
                return True
            if self.db.work_codes(chat)==[menu.code] and not self.db.is_roster_feed(chat):
                local_order = menu
        if _SHARED_ROOM_ORDER.fullmatch(body) and _direct_worker_author(message):
            codes = self.db.work_codes(chat)
            if len(codes) == 1 and not self.db.is_roster_feed(chat) and not self.db.is_ovn_source(chat, source_topic(message)):
                try:
                    local_order = _shared_room_slot(body, codes[0], message["date"])
                except OrderError as error:
                    self.reply(message, error.english)
                    return True
        local_order = local_order or self.db.different_room_order(message)
        if local_order:
            result = self.db.reserve(chat, mid, local_order.code, local_order.start, local_order.minutes,
                                     local_order.amount, work_confirmed=True, room_priority=not message.get("reply_to_message"),
                                     posted=message["date"], topic=source_topic(message))
            if result.status == "conflict":
                self.reply(message, f"{local_order.code} already has a booking at this time. Please check the original message.")
            return True
        if not edited and not message.get("edit_date") and self.review_wrong_room_order(message, text):
            return False  # Review owns the mismatch notice; allow normal translation.
        target = message.get("reply_to_message") or {}
        if (target.get("chat", {}).get("id") == chat and message.get("date")
                and not edited and not message.get("edit_date") and _direct_worker_author(message, allow_quote=True)
                and not target.get("is_automatic_forward") and not any(k.startswith("forward_") for k in target)
                and self.db.is_destination(chat)):
            if re.fullmatch(r"r(?:\s+[^?？\n]{1,64})?", text, _FLAGS):
                self.db.note_ordinary_arrival(message, target)
            clock = _retime_clock(message)
            if clock is not None:
                result = self.db.reschedule_work_reply(chat, mid, target.get("message_id"), clock, message["date"])
                if result.status == "rescheduled":
                    booking = result.booking
                    slot = _slot_range(booking.start, booking.end, duty_day(booking.start))
                    self.reply(message, f"Time updated · {booking.code} · {slot}")
                elif result.status == "conflict":
                    self.reply(message, "The new time overlaps a booking, an overnight hold or a time already held by the work group. The original time is still reserved.")
                elif result.status in {"past", "inactive", "unmatched_group"}:
                    self.reply(message, "This booking could not be moved. Please check its current status and the new time.")
                if result.status != "unmatched":
                    return True
        if _direct_worker_author(message) and message.get("date"):
            if (not edited and not message.get("edit_date") and _WORK_OVERNIGHT_ONLY.fullmatch(text)
                    and not self.db.is_source(chat, source_topic(message))):
                return self.db.record_overnight_only(chat, mid, message["date"]) is not None
            resume = parse_work_resume(text, message["date"])
            if (not resume and not edited and not message.get("edit_date")
                    and self.db.is_destination(chat) and not self.db.is_ovn_source(chat, source_topic(message))):
                until = self.db.return_confirmation(message, text)
                if until:
                    resume = until, False
            if resume:
                until, short = resume
                reply = message.get("reply_to_message") or {}
                reply_mid = reply.get("message_id") if reply.get("chat", {}).get("id") == chat else None
                if short and reply_mid and _answers_shift_question(message, reply, text):
                    short = False
                if self.db.record_work_resume(chat, mid, message["date"], message.get("edit_date", message["date"]),
                                              until, reply_mid=reply_mid, short=short,
                                              review_reference=_shift_review_reference(message, self.owner)):
                    return True
        body = text or (message.get("caption") or "").strip()
        if (_direct_worker_author(message) and self.db.is_destination(chat)
                and (_OVN_MARKER.search(body) or _LONG_TERM_LINE.search(body) or _ROOM_PACKAGE.search(body)
                     or _ARRIVAL_PACKAGE.match(body) or _CLOCK_PRICE_OVN.match(body) or _RECEIPT_ARRIVAL.match(body))):
            try:
                compact = parse_compact_overnight(body, datetime.fromtimestamp(message["date"], MYT))
            except OrderError as error:
                self.reply(message, error.english)
                return True
            if compact:
                self.record_work_overnight(message, compact)
                return True
        if self.observe_outcall(message, text, edited=edited):
            return True
        if edited:
            # An existing booking's edits are handled by observe_booking_revision.
            # A bare photo can acquire its first complete order in a later caption.
            if message.get("photo") and not text and body and _direct_worker_author(message):
                line = _ordinary_work_line(body, posted=message["date"])
                if line and self._ordinary_fields_complete(line) and not _NONBOOKING.search(body):
                    try:
                        slot = parse_order(line, datetime.fromtimestamp(message["date"], MYT))
                    except OrderError:
                        return False
                    if (slot and self.db.work_codes(chat) == [slot.code] and not slot.overnight
                            and _timestamp(slot.start) >= (message.get("edit_date") or message["date"])):
                        return self._record_room_booking(message)
            return False
        if self.observe_extension(message, text):
            return True
        if self.db.ordinary_visit(message, text) or self.db.finish_named_checkin(message, text):
            return True
        if mirror == "possible_return":
            codes = self.db.work_codes(chat)
            if len(codes) == 1:
                body = text or (message.get("caption") or "").strip()
                self.db.flag_checkin_review(message, codes[0], body)
            return True
        shift_end = _WORK_SHIFT_END.fullmatch(text)
        self_off = _SELF_OFF.fullmatch(text) and not _UNCERTAIN_OFF.search(text)
        if (self_off or shift_end) and not message.get("edit_date") and _direct_worker_author(message):
            code = None if self_off else shift_end["code"]
            return self.db.end_work_shift(chat, message["date"], code,
                                          review_reference=_shift_review_reference(message, self.owner)) is not None
        if not message.get("edit_date") and message.get("date") and _direct_worker_author(message):
            cue = _room_arrival_cue(message)
            if cue and self.db.note_unbooked_room_arrival(message, cue):
                return True
        if self.db.context_dispatch(message, create=True):
            return True
        return self._record_room_booking(message)

    def _record_room_booking(self, message):
        chat, mid = message["chat"]["id"], message["message_id"]
        text = (message.get("text") or "").strip()
        if not text and message.get("photo") and message.get("caption"):
            if not _direct_worker_author(message) or not self.db.is_destination(chat):
                return False
            text = message["caption"].strip()
            message = dict(message, text=text, entities=message.get("caption_entities") or [])
        if (("\n" in text or text.lower().startswith("book ")) and _direct_worker_author(message)
                and self.db.is_destination(chat)):
            try:
                pair = parse_work_pair(message)
                if pair:
                    result = self.db.record_work_pair(chat, mid, pair)
                    codes = " + ".join(pair.codes)
                    if result == "conflict":
                        self.reply(message, f"The details for {codes} do not match the original booking. No time slots were added or changed. Please check the original message.")
                    elif result == "inactive":
                        self.reply(message, f"The original booking for {codes} was released. These details did not reserve it again. Send a new Book confirmation to rebook.")
                    elif result == "wrong_group":
                        self.reply(message, "This booking was not recorded. Check that both codes are linked, then confirm in either person's work group.")
                    elif result == "pending":
                        self.reply(message, f"Time reserved for both codes ({codes}). The amount is still needed.")
                    return True
            except OrderError as error:
                self.reply(message, error.english)
                return True
        order_line = _ordinary_work_line(text, posted=message.get("date"))
        explicit = _EXPLICIT_BOOKING.fullmatch(text) if len(text) <= 200 else None
        if (text and not explicit and _direct_worker_author(message)
                and (not order_line or not self._ordinary_fields_complete(order_line))
                and not self.db.is_roster_feed(chat) and not self.db.is_ovn_source(chat,source_topic(message))):
            bound = self.db.work_codes(chat)
            if len(bound)==1:
                order_line = _room_booking_fields(text,bound[0]) or order_line
        review_text = text
        if (explicit and _direct_worker_author(message) and self.db.work_codes(chat) == [explicit["code"].upper()]
                and not self.db.is_roster_feed(chat) and not self.db.is_ovn_source(chat, source_topic(message))):
            price = explicit["price"].lower().removeprefix("rm").replace(",", "").strip()
            if Decimal(price) <= 0:
                return True
            order_line = f"{explicit['code']} {explicit['clock']} {price} {explicit['duration'] or ''}".strip()
            review_text = order_line
        if order_line is None:
            self.observe_work_overnight(message)
            self.review_unbooked_work_order(message, text, "unparsed")
            return False
        header = _HEADER.fullmatch(order_line)
        if not header or not _LOOKS_LIKE_ORDER.match(header["body"]) or re.search(r"\bOVN\b", header["body"], _FLAGS):
            return False
        target = self.db.get_route(header["code"])
        if target != chat:
            if ((target is not None or header["code"].isdigit()) and _direct_worker_author(message)
                    and self.db.is_destination(chat) and not self.db.is_source(chat, source_topic(message))
                    and not _NONBOOKING.search(text) and _BODY.fullmatch(header["body"])):
                self.explain_work_code(message, header["code"].upper(), "Booking not recorded. Please check the code.")
            return False
        if not _direct_worker_author(message) or _NONBOOKING.search(text):
            return True
        try:
            order = parse_order(order_line, datetime.fromtimestamp(message["date"], MYT))
        except OrderError as error:
            if not self.review_unbooked_work_order(message, review_text, "unparsed"):
                self.reply(message, error.english)
            return True
        if order is not None and not order.overnight:
            result = self.db.reserve(chat, mid, order.code, order.start, order.minutes, order.amount, work_confirmed=True,
                                     room_priority=not message.get("reply_to_message"), posted=message["date"], topic=source_topic(message))
            if message.get("reply_to_message") and result.status in {"new", "matched", "duplicate", "observed"}:
                self.db.link_reviewed_work_reply(message, order, self.owner)
            if result.status == "conflict" and not self.review_unbooked_work_order(message, review_text, "conflict"):
                self.reply(message, f"{order.code} already has a booking at this time. No new booking was added. Please ask the person in charge to check the original message.")
        return True

    def observe_work_overnight(self, message):
        chat = message["chat"]["id"]
        lines = _work_confirmation_lines(message)
        if lines is None:
            return
        if self.db.get_route(lines[1]) != chat:
            if self.db.is_destination(chat):
                self.reply(message, "Overnight booking not recorded. The code does not match this work group. Please check the code and group.")
            return
        try:
            order = parse_work_overnight(lines, datetime.fromtimestamp(message["date"], MYT))
        except OrderError as error:
            self.reply(message, error.english)
            return
        self.record_work_overnight(message, order)

    def record_work_overnight(self, message, order):
        result = self.db.record_work_overnight(message["chat"]["id"], message["message_id"], order)
        if result == "wrong_group":
            self.reply(message, "Overnight booking not recorded. The code does not match this work group. Please check the code and group.")
        if result == "conflict":
            self.reply(message, f"{order.code} already has a booking at this time. No new booking was added. Please ask the person in charge to check the original message.")

    def observe_morning(self, message):
        text = message.get("text") or message.get("caption")
        if not self.owner or not group(message):
            return False
        chat = message["chat"]["id"]
        if not self.db.is_roster_feed(chat):
            return False
        sent = message["date"]
        mid = message["message_id"]
        revision = message.get("edit_date") or sent
        previous_day = self.db.roster_post_day(chat, sent, mid) if message.get("edit_date") else None
        day = None
        try:
            hotel = parse_hotel(text or "")
            if hotel is not None:
                return self.db.import_duty(hotel.day, list(hotel.windows), sent, mid, revision,
                                           source_chat=chat, windows=hotel.windows, check_feed=True,
                                           overnight=hotel.overnight)
            posted_day = duty_day(datetime.fromtimestamp(sent, MYT))
            if posted_day == duty_day(self.now()):
                day = posted_day
                codes = parse_morning(text, self.db.get_route)
                if codes is not None:
                    return self.db.import_duty(day, codes, sent, mid, revision,
                                               source_chat=chat, check_feed=True)
            if previous_day is None:
                return False
            day = previous_day
            raise MorningFormatError("编辑后的消息里找不到完整名单。")
        except MorningFormatError as error:
            invalid_day = getattr(error, "day", None) or previous_day or day
            if invalid_day is None:
                notice = f"早班名单日期需要核对。{error}"
            elif self.db.import_duty(invalid_day, None, sent, mid, revision,
                                     source_chat=chat, check_feed=True):
                notice = f"{invalid_day:%d/%m} 的早班名单需要核对。{error}"
            else:
                return False
            try:
                self.tg.send(self.owner, notice + " 请修改原名单或发一份完整名单。")
            except (SendRejected, SendUncertain):
                print("名单待核对，未能向负责人送达提醒。", file=sys.stderr)
            return False

    def order(self, message, text, manual=False):
        source = message["chat"]["id"]
        mid = message["message_id"]
        if self.db.lookup(source, mid):
            return
        sent = datetime.fromtimestamp(message["date"], MYT)
        try:
            order = parse_order(text, sent, allow_past=manual)
        except OrderError as error:
            if not manual and _passive_sp_order(message, text):
                return
            self.reply(message, str(error) if manual else error.english)
            return
        if order is None:
            if manual:
                self.reply(message, "补登记格式：/record MM 5pm 680 1h")
            return
        if not manual and order.start < self.now().replace(second=0, microsecond=0):
            self.reply(message, f"The start time for {order.code} has passed. Please check the date and time and resend the booking.")
            return
        result = self.db.reserve(source, mid, order.code, order.start, order.minutes, order.amount,
                                 topic=source_topic(message), overnight=order.overnight, record_only=True, posted=message["date"],
                                 origin=_sp_source_title(message["chat"].get("title") or ""))
        booking = result.booking
        if manual and result.status == "matched":
            self.reply(message, f"这笔预约已登记 #{booking.id} · {booking.code} · {interval(booking)}。")
        elif result.status == "conflict":
            self.reply(message, f"⛔ {order.code} 撞期。已有预约 #{booking.id}，{interval(booking)}。这笔未登记，请换时间。" if manual else
                       f"⛔ {order.code} is already booked for {interval(booking)} (#{booking.id}). Please choose another time.")
        elif result.status == "travelling":
            self.reply(message, f"{order.code} 已出发外出，这个时段暂不可接单。" if manual else
                       f"{order.code} has already left for an outcall and is unavailable at this time.")
        elif result.status == "no_route":
            self.reply(message, f"编号 {order.code} 还没绑定工作群，请负责人先到对应群发 /bind {order.code}，再重新下单。" if manual else
                       f"{order.code} is not linked to a work group. Ask the person in charge to send /bind {order.code} in that group, then resend the booking.")
        elif result.status == "need_duration":
            self.reply(message, f"{order.code} 这单要留多久？请编辑原订单，在金额后加 1h 或 90min 等实际时长，再安排。" if manual else
                       f"How long should we reserve for {order.code}? Edit the original booking and add the duration after the amount, e.g. 1h or 90min.")
        elif manual and result.status == "new":
            self.reply(message, f"已补登记 #{booking.id} · {booking.code} · {interval(booking)}。")


# Attach SP booking handlers to the existing pyTelegramBotAPI receiver.

log = logging.getLogger(__name__)
OWNER_GROUP = {"/source", "/unsource", "/bind", "/unbind", "/rosterfeed"}
OWNER_PRIVATE = {"/duration", "/release", "/delivered"}


def _replied_board_kind(message, username):
    previous = message.get("reply_to_message") or {}
    author = previous.get("from") or {}
    if (previous.get("chat", {}).get("id") == message["chat"]["id"]
            and source_topic(previous) == source_topic(message)
            and author.get("is_bot") and author.get("username", "").lower() == username
            and not any(k.startswith("forward_") for k in previous)
            and previous.get("text")):
        return {"Now": "now", "Ovn list": "ovn"}.get(previous["text"].splitlines()[0])
    return None


_BOARD_FOOTER = re.compile(r"\n\n最后更新：\d{2}/\d{2}/\d{4} \d{1,2}:\d{2}:\d{2}(?:am|pm)（马来西亚时间）\Z")


def _stamp_board(body, instant):
    local = instant.astimezone(MYT)
    clock = local.strftime("%I:%M:%S%p").lstrip("0").lower()
    return f"{body}\n\n最后更新：{local:%d/%m/%Y} {clock}（马来西亚时间）"


def _board_states(pages):
    """Index exact worker tokens from the already rendered board, including named workers."""
    states = {}
    for _, page in pages:
        waiting_section = ""
        for line in _BOARD_FOOTER.sub("",page).splitlines()[1:]:
            if line in ("OVN Booking", "Ovn Booking wait confirm"):
                break
            if line in (_PAID_OVN_WAIT,"已出单，时间待补","Mirror 等待","外出待确认","顾客未到，继续等","提前预约待确认","有单，待签到","顾客已到，等待签到"):
                waiting_section = line
                continue
            prefix, _, members = line.partition(" ")
            if not (prefix=="国旗未注明" or re.fullmatch(r"[🇦-🇿]+",prefix)):
                continue
            for member in members.split("/"):
                code, _, clock = member.partition("👉")
                if valid_code(code):
                    state = waiting_section or "有空"
                    if clock:
                        state = (waiting_section+" " if waiting_section else "最早 ") + clock
                    states[code] = state
    return states


class _LiveAvailabilityBoards:
    """Edit the latest requested Now and Ovn replies in each chat or forum topic."""
    def __init__(self, db, client, owner, username, report_user_id=None):
        self.db = db
        self.client = client
        self.owner = owner
        self.username = username
        self.report_user_id = report_user_id
        self.lock = threading.Lock()
        self.retry_at = {}
        self.flood_until = 0

    def _save(self, db, key, command, duration, pages, private):
        db.execute("""INSERT OR REPLACE INTO live_availability
                   (chat,topic,kind,command_mid,duration,pages,private) VALUES (?,?,?,?,?,?,?)""",
                   (*key, command, duration, json.dumps(pages,ensure_ascii=False), private))

    def _deliver(self, key, command, duration, pages, private, index, page, *, publish=False, pending=None):
        # A saved intent distinguishes an uncertain HTTP result from a confirmed edit.
        chat, topic, _ = key
        before = json.dumps(pages,ensure_ascii=False)
        if pending is None:
            mode = "publish" if publish else "append" if index==len(pages) else "edit"
            mid = pages[index][0] if mode=="edit" else None
            now = datetime.now(MYT)
            body, markup = page if isinstance(page, tuple) else (page, None)
            text = body if key[2] == "ovndates" else _stamp_board(body, now)
            with self.db._write() as db:
                event = db.execute("""INSERT INTO availability_board_history
                        (chat,topic,kind,command_mid,duration,page_no,action,mid,stamp,before_pages,proposed_text,proposed_markup)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (*key,command,duration,index,mode,mid,_timestamp(now),before,text, json.dumps(markup) if markup is not None else None)).lastrowid
        else:
            event, mid, text = pending["id"], pending["mid"], pending["proposed_text"]
            markup = json.loads(pending["proposed_markup"]) if pending["proposed_markup"] else None
            mode = "edit"

        options = {"reply_markup": markup} if markup is not None else {}
        try:
            if mode=="edit":
                try:
                    acknowledgement = self.client._call("editMessageText", {"chat_id":chat,"message_id":mid,"text":text,**options})
                    if isinstance(acknowledgement,dict) and "text" in acknowledgement and (
                            acknowledgement.get("message_id")!=mid or acknowledgement["text"]!=text):
                        raise SendUncertain("Telegram 返回的名单与本次更新不一致")
                except BoardMessageMissing:
                    if key[2] != "now" and not key[2].startswith("list:"):
                        raise
                    with self.db._write() as db:
                        # A lost acknowledgement cannot be retried safely. Space
                        # confirmed replacements apart if a chat removes them again.
                        prior = db.execute("""SELECT 1 FROM availability_board_history
                            WHERE chat=? AND topic=? AND kind=? AND command_mid=? AND page_no=?
                                AND action='replace' AND (status='pending' OR
                                    (status='confirmed' AND confirmed_at>?)) LIMIT 1""",
                                           (*key,command,index,_timestamp(datetime.now(MYT))-900)).fetchone()
                        if prior:
                            raise
                        db.execute("UPDATE availability_board_history SET action='replace' WHERE id=?", (event,))
                    mode = "replace"
            if mode != "edit":
                if topic > 1:
                    options["message_thread_id"] = topic
                mid = self.client.send(chat,text,reply_to=command,**options)
                if type(mid) is not int:
                    raise SendUncertain("名单发送结果缺少消息编号")
        except SendRejected:
            with self.db._write() as db:
                db.execute("UPDATE availability_board_history SET status='rejected' WHERE id=?",(event,))
            raise

        after = [] if mode=="publish" else list(pages)
        delivered = [mid, text] if markup is None else [mid, text, markup]
        if mode in ("edit","replace"):
            after[index] = delivered
        else:
            after.append(delivered)
        old_states = _board_states(pages) if key[2] in ("now", "ovn") else {}
        new_states = _board_states(after) if key[2] in ("now", "ovn") else {}
        with self.db._write() as db:
            db.execute("""UPDATE availability_board_history SET status='confirmed',mid=?,confirmed_at=?,after_pages=?
                          WHERE id=?""",(mid,_timestamp(datetime.now(MYT)),json.dumps(after,ensure_ascii=False),event))
            db.executemany("INSERT INTO availability_board_changes(event,code,old_state,new_state) VALUES(?,?,?,?)",
                           ((event,code,old_states.get(code),new_states.get(code))
                            for code in old_states.keys() | new_states.keys()
                            if old_states.get(code)!=new_states.get(code)))
            if mode == "publish" and private and key[2] == "now" and pages:
                db.execute("""INSERT OR REPLACE INTO live_availability(chat,topic,kind,command_mid,duration,pages,private)
                    SELECT chat,topic,'now_previous',command_mid,duration,pages,private FROM live_availability
                    WHERE chat=? AND topic=? AND kind='now'""", key[:2])
            self._save(db,key,command,duration,after,private)
        pages[:] = after

    def _resume_edits(self, key, command, duration, pages, private):
        with self.db._lock:
            pending = self.db._db.execute("""SELECT id,mid,page_no,proposed_text,proposed_markup FROM availability_board_history
                     WHERE chat=? AND topic=? AND kind=? AND command_mid=? AND action='edit' AND status='pending'
                     ORDER BY id""", (*key,command)).fetchall()
        for row in pending:
            index = row["page_no"]
            if index<len(pages) and pages[index][0]==row["mid"]:
                self._deliver(key,command,duration,pages,private,index,None,pending=row)

    def publish(self, message, kind, duration, texts):
        board_kind = f"list:{duration}" if kind == "list" else kind
        key = (message["chat"]["id"], source_topic(message) or 0, board_kind)
        private = message["chat"]["type"] == "private"
        if kind == "ovnbook" and not can_view_overnight_orders(message, self.owner, self.report_user_id):
            return
        command = message["message_id"]
        with self.lock:
            with self.db._lock:
                current = self.db._db.execute("SELECT * FROM live_availability WHERE chat=? AND topic=? AND kind=?",
                                              key).fetchone()
            if current and current["command_mid"] >= command:
                return
            pages = json.loads(current["pages"]) if current else []
            if current:
                self._resume_edits(key,current["command_mid"],current["duration"],pages,bool(current["private"]))
            previous = message.get("reply_to_message") or {}
            if current and message.get("text", "").strip() == "更新":
                self.db.availability_changed.set()
                return
            if not current and _replied_board_kind(message, self.username) == kind:
                pages = [[previous["message_id"], previous["text"]]]
                with self.db._write() as db:
                    self._save(db,key,command,duration,pages,private)
            else:
                self._deliver(key,command,duration,pages,private,0,texts[0],publish=True)
            self.retry_at.pop(key, None)
            self._sync(key, command, duration, pages, texts, private)

    def _sync(self, key, command, duration, pages, texts, private):
        self._resume_edits(key,command,duration,pages,private)
        retired = "本页已并入前页。"
        if key[2] == "ovnbook":
            retired = (retired, {"inline_keyboard": []})
        for index in range(max(len(pages),len(texts))):
            page = texts[index] if index<len(texts) else retired
            body, markup = page if isinstance(page, tuple) else (page, None)
            if index<len(pages):
                old = pages[index][1]
                # On upgrade even an unchanged legacy page needs its first timestamp.
                old_markup = pages[index][2] if len(pages[index]) > 2 else None
                if old_markup == markup and ((key[2] == "ovndates" and old == body) or (old != body and _BOARD_FOOTER.sub("",old)==body)):
                    continue
            self._deliver(key,command,duration,pages,private,index,page)

    def ask_waiting_rooms(self, now):
        stamp = int(now.timestamp())
        with self.db._lock:
            rows = self.db._db.execute("""SELECT w.* FROM booking_waits w JOIN bookings b ON b.id=w.booking_id
                JOIN routes r ON r.code=b.code AND r.target=w.chat
                WHERE b.state='sent' AND w.follow_up<=? AND w.retry_at<=? AND w.prompt_mid IS NULL
                ORDER BY w.follow_up LIMIT 20""",(stamp,stamp)).fetchall()
        for row in rows:
            # Match this specific wait, including an edit of the same Telegram message.
            # A new wait, cc or check-in during delivery invalidates this attempt.
            key = (row["booking_id"],row["mid"],row["posted"])
            with self.db._write() as db:
                claimed = db.execute("""UPDATE booking_waits SET retry_at=? WHERE booking_id=? AND mid=?
                    AND posted=? AND prompt_mid IS NULL AND retry_at<=?""",(stamp+120,*key,stamp))
                if not claimed.rowcount:
                    continue
            try:
                question = ("Has the customer checked in? Reply In to start, wait to extend 15 minutes, or cc to cancel."
                            if row["arrived"] else WAIT_QUESTION)
                prompt = self.client.send(row["chat"],question,reply_to=row["mid"] if row["mid"]>0 else None,
                                          message_thread_id=row["topic"] or None)
            except SendRejected as exc:
                delay = max(60,exc.retry_after or (300 if exc.code in (400,403) else 60))
                with self.db._write() as db:
                    db.execute("""UPDATE booking_waits SET retry_at=? WHERE booking_id=? AND mid=?
                        AND posted=? AND prompt_mid IS NULL""",(stamp+delay,*key))
                continue
            except SendUncertain:
                continue
            delivered = max(stamp,int(datetime.now(MYT).timestamp()))
            with self.db._write() as db:
                db.execute("""UPDATE booking_waits SET prompt_mid=?,answer_by=? WHERE booking_id=?
                    AND mid=? AND posted=? AND prompt_mid IS NULL""",(prompt,delivered+WAIT_REPLY_SECONDS,*key))

    def ask_pending_delays(self, now):
        self.ask_waiting_rooms(now)
        active_early = """status='pending' AND EXISTS (SELECT 1 FROM bookings b JOIN routes r
            ON r.code=b.code AND r.target=b.target_chat WHERE b.id=early_bookings.booking_id AND b.state='sent'
            AND b.starts=early_bookings.scheduled AND b.target_chat=early_bookings.chat)"""
        for table,condition,expiry in (("early_bookings",active_early,"expires"),("dispatch_questions","done=0","expires"),("room_dispatches","closed=0 AND booking_id IS NULL AND posted+30<="+str(int(now.timestamp())),"expires"),("room_delays","pending=1","ends"),
                                       ("shift_clarifications","done=0","expires")):
            self._send_due_questions(now, table, condition, expiry)

    def _send_due_questions(self, now, table, condition, expiry):
        stamp = int(now.timestamp())
        with self.db._lock:
            rows = self.db._db.execute(f"""SELECT * FROM {table} WHERE {condition} AND {expiry}>?
                AND prompt IS NULL AND retry_at<=? ORDER BY posted LIMIT 10""", (stamp,stamp)).fetchall()
        for row in rows:
            key = row["chat"], row["mid"]
            current_question = " AND scheduled=?" if table=="early_bookings" else ""
            version = (row["scheduled"],) if current_question else ()
            with self.db._write() as db:
                if not db.execute(f"""UPDATE {table} SET retry_at=? WHERE chat=? AND mid=?
                        AND {condition} AND prompt IS NULL AND retry_at<=?{current_question}""", (stamp+120,*key,stamp,*version)).rowcount:
                    continue
            try:
                if table == "early_bookings":
                    question = _early_question(row["code"], datetime.fromtimestamp(row["scheduled"], MYT))
                elif table == "shift_clarifications":
                    proposed = datetime.fromtimestamp(row["until"], MYT) if row["until"] is not None else None
                    question = _confirm_shift_text(_slot_time(proposed, date.fromisoformat(row["day"])) if proposed else None)
                elif table == "room_dispatches":
                    details = json.loads(row["fields"])
                    missing = "start time and duration" if details.get("overnight") and "hours" not in details else "expected arrival time"
                    question=f"I have recorded the booking for {row['code']}. Please reply with the {missing}, or cc to cancel."
                elif table == "room_delays":
                    question = DELAY_QUESTION
                else:
                    question = _dispatch_question(row["hours"], row["venue"], row["base"])
                mid = self.client.send(row["chat"], question, reply_to=row["mid"] if row["mid"]>0 else None,
                                       message_thread_id=row["topic"] or None, require_reply=True)
            except SendRejected as error:
                retry = stamp + max(60,error.retry_after or 0) if error.code == 429 else row[expiry]
                with self.db._write() as db:
                    db.execute(f"UPDATE {table} SET retry_at=? WHERE chat=? AND mid=?{current_question}", (retry,*key,*version))
                continue
            except SendUncertain:
                continue
            with self.db._write() as db:
                db.execute(f"UPDATE {table} SET prompt=? WHERE chat=? AND mid=?{current_question}", (mid,*key,*version))

    def remind_booking_overlaps(self, now):
        stamp = _timestamp(now)
        with self.db._write() as db:
            db.execute("""INSERT OR IGNORE INTO overlap_notices(newer,older,chat,starts,ends,old_start,old_end,topic)
                SELECT newer,older,chat,starts,ends,old_start,old_end,topic FROM room_booking_overlaps
                WHERE min(ends,old_end)>?""",(stamp,))
            rows = db.execute("""SELECT a.id,a.chat,a.topic,v.*,o.amount AS old_amount,n.amount AS new_amount,
                    CASE WHEN o.source_chat=a.chat AND o.source_message>0 THEN o.source_message
                         WHEN o.target_chat=a.chat AND o.target_message>0 THEN o.target_message END AS old_mid
                FROM overlap_notices a JOIN room_booking_overlaps v
                USING(newer,older,chat,starts,ends,old_start,old_end)
                JOIN bookings o ON o.id=v.older JOIN bookings n ON n.id=v.newer
                WHERE a.decision IS NULL AND a.prompt IS NULL AND a.retry_at<=? AND min(v.ends,v.old_end)>?""",
                (stamp,stamp)).fetchall()
        for row in rows:
            with self.db._write() as db:
                if not db.execute("""UPDATE overlap_notices SET retry_at=? WHERE id=? AND prompt IS NULL
                                    AND decision IS NULL AND retry_at<=?""",(stamp+120,row["id"],stamp)).rowcount:
                    continue
            def slot(start,end):
                begin=datetime.fromtimestamp(start,MYT)
                return _slot_range(begin,datetime.fromtimestamp(end,MYT),duty_day(begin))
            minutes=(row["seconds"]+59)//60
            old_price = f" · RM{row['old_amount']}" if row["old_amount"] else ""
            new_price = f" · RM{row['new_amount']}" if row["new_amount"] else ""
            chat = str(row["chat"])
            lines = [f"⚠️ {row['code']} overlaps by {minutes} minutes",
                     f"Original booking #{row['older']} · {slot(row['old_start'],row['old_end'])}{old_price}"]
            if row["old_mid"] and chat.startswith("-100") and chat[4:].isdigit():
                lines.append(f"Open original booking: https://t.me/c/{chat[4:]}/{row['old_mid']}")
            lines.extend([f"New booking #{row['newer']} · {slot(row['starts'],row['ends'])}{new_price}",
                          f"Overlap: {slot(max(row['starts'],row['old_start']),min(row['ends'],row['old_end']))}",
                          "Reply new to confirm the new booking or cc to cancel it."])
            question = "\n".join(lines)
            try:
                prompt=self.client.send(row["chat"],question,reply_to=row["original"] or None,
                                        message_thread_id=row["topic"] or None)
            except SendRejected as error:
                with self.db._write() as db:
                    db.execute("UPDATE overlap_notices SET retry_at=? WHERE id=?",
                               (stamp+max(60,error.retry_after or 0),row["id"]))
                continue
            except SendUncertain:
                continue
            with self.db._write() as db:
                db.execute("UPDATE overlap_notices SET prompt=? WHERE id=?",(prompt,row["id"]))

    def remind_off_bookings(self, now):
        day = duty_day(now)
        stamp = _timestamp(now)
        with self.db.read_snapshot():
            refs = self.db._db.execute("""SELECT s.chat,s.mid,s.code,s.starts,s.minutes,
                    e.ended_at, d.day IS NOT NULL AND m.code IS NULL AND a.opens IS NULL AS absent
                FROM pending_ovn_references s
                LEFT JOIN effective_shift_ends e USING(day,code)
                LEFT JOIN duty_days d USING(day) LEFT JOIN duty_members m USING(day,code)
                LEFT JOIN room_shift_starts a USING(day,code)
                WHERE s.day=? ORDER BY s.chat,s.mid,s.code""",(day.isoformat(),)).fetchall()
            status = self.db.overnight_roster_status(day)
        for (chat,mid), group_rows in groupby(refs,itemgetter("chat","mid")):
            rows = list(group_rows)
            conflicts = []
            for r in rows:
                if r["starts"] and r["minutes"] and r["starts"] + r["minutes"]*60 <= stamp:
                    continue
                if r["ended_at"] is not None and r["ended_at"] <= (r["starts"] or stamp):
                    reason = "已 OFF"
                elif status.get(r["code"]) == "out":
                    reason = "已 OUT"
                elif r["absent"]:
                    reason = "不在当天 Working List"
                else:
                    continue
                conflicts.append((r["code"],reason))
            if not conflicts:
                continue
            codes = "+".join(r["code"] for r in rows)
            key = (chat,mid,day.isoformat(),",".join(code for code,_ in conflicts))
            with self.db._write() as db:
                claimed = db.execute("""INSERT INTO ovn_off_alerts VALUES(?,?,?,?,NULL)
                    ON CONFLICT(chat,mid,day,workers) DO UPDATE SET retry_at=NULL
                    WHERE retry_at<=?""",(*key,stamp)).rowcount
            if not claimed:
                continue
            details = "、".join(code+" "+reason for code,reason in conflicts)
            try:
                self.client.send(chat, f"⚠️ {day:%d/%m} OVN {codes}：{details}。请核对，需取消这张预约请回复原单 cc。",
                                 reply_to=mid, require_reply=True)
                print(f"OVN OFF reminder delivered for {codes} ({key[-1]})", flush=True)
            except SendRejected as exc:
                if exc.code == 429:
                    with self.db._write() as db:
                        db.execute("""UPDATE ovn_off_alerts SET retry_at=? WHERE
                            chat=? AND mid=? AND day=? AND workers=?""",(stamp+max(60,exc.retry_after or 0),*key))
                log.warning("OVN OFF reminder rejected for %s (%s)",codes,exc.code)
            except SendUncertain:
                log.warning("OVN OFF reminder delivery unconfirmed for %s",codes)

    def note_board_failure(self,key,board):
        with self.db._write() as db:
            row=db.execute("""INSERT INTO board_sync_failures VALUES(?,?,?,?,1,0)
                ON CONFLICT(chat,topic,kind) DO UPDATE SET command_mid=excluded.command_mid,
                attempts=CASE WHEN command_mid=excluded.command_mid THEN attempts+1 ELSE 1 END,
                warned=CASE WHEN command_mid=excluded.command_mid THEN warned ELSE 0 END RETURNING attempts,warned""",
                (*key,board["command_mid"])).fetchone()
            if row["attempts"]<2 or row["warned"]:
                return
            db.execute("UPDATE board_sync_failures SET warned=1 WHERE chat=? AND topic=? AND kind=?",key)
        link=f"https://t.me/c/{str(key[0])[4:]}/{board['command_mid']}" if str(key[0]).startswith("-100") else ""
        try:
            self.client.send(self.owner,f"/{key[2]} 上一条名单更新失败两次，正在重试。{link}")
        except (SendRejected,SendUncertain):
            log.warning("名单更新异常提醒送达未确认。")

    def refresh(self, now, stopped=None):
        self.db.settle_overnight_holds(now)
        self.db.release_no_shows(now)
        timestamp = now.timestamp()
        if timestamp < self.flood_until:
            return
        self.remind_booking_overlaps(now)
        self.remind_off_bookings(now)
        self.ask_pending_delays(now)
        self.db.restore_future_room_slots(now, recent=True)
        self.db.reconcile_room_arrivals(now)
        self.db.retry_dispatch_intake(now)
        for row in self.db.reconcile_intake(now):
            key=(row["chat"],row["mid"])
            # Claim before sending. An uncertain acknowledgement must not repeat the same private alert.
            with self.db._write() as db:
                claimed=db.execute("UPDATE booking_intake SET notice=1 WHERE chat=? AND mid=? AND notice=0",key)
                if not claimed.rowcount:
                    continue
            try:
                link=f"https://t.me/c/{str(key[0])[4:]}/{key[1]}" if str(key[0]).startswith("-100") else ""
                posted = datetime.fromtimestamp(row["posted"], MYT)
                detail = " ".join(row["body"].split())[:200]
                self.client.send(self.owner, f"{row['code']} · {posted:%I:%M%p} · 疑似漏单，尚未对到账本。"
                                 f"\n原文：{detail}" + (f"\n{link}" if link else ""))
            except SendRejected as exc:
                with self.db._write() as db:
                    db.execute("UPDATE booking_intake SET notice=0,retry_at=? WHERE chat=? AND mid=?",
                               (int(timestamp)+max(60,exc.retry_after or 60),*key))
            except SendUncertain:
                log.warning("漏单提醒送达待确认。")
        with self.db._lock:
            keys = self.db._db.execute("SELECT chat, topic, kind FROM live_availability ORDER BY chat,topic,kind").fetchall()
        rendered = {}
        for chat, topic, kind in keys:
            key = chat, topic, kind
            if stopped and stopped.is_set():
                return
            if timestamp < self.retry_at.get(key, 0):
                continue
            with self.lock:
                with self.db._lock:
                    board = self.db._db.execute("SELECT * FROM live_availability WHERE chat=? AND topic=? AND kind=?", key).fetchone()
                if board is None:
                    continue
                duration = board["duration"]
                private = bool(board["private"])
                if kind == "ovnbook" and not private:
                    continue
                audience = chat if private else None
                cache_key = kind, duration, audience
                if cache_key not in rendered:
                    message = {"chat": {"id": chat, "type": "private" if private else "supergroup"},
                               "message_id": board["command_mid"]}
                    if private:
                        message["from"] = {"id": chat}
                        if not can_view_overnight_orders(message, self.owner, self.report_user_id):
                            continue
                    bot = BookingBot(self.db, self.client, self.owner, self.username, clock=lambda: now,
                                     report_user_id=self.report_user_id)
                    rendered[cache_key] = bot.board_pages(message, "list" if kind.startswith("list:") else kind, duration)
                try:
                    self._sync(key, board["command_mid"], duration, json.loads(board["pages"]),
                               rendered[cache_key], private)
                    self.retry_at.pop(key, None)
                    with self.db._lock:
                        self.db._db.execute("DELETE FROM board_sync_failures WHERE chat=? AND topic=? AND kind=?",key)
                except SendRejected as exc:
                    if exc.code == 429:
                        self.flood_until = datetime.now(MYT).timestamp() + max(1, exc.retry_after or 5)
                        return
                    self.note_board_failure(key,board)
                    self.retry_at[key] = timestamp + (300 if exc.code in (400,403) else 10)
                except SendUncertain:
                    self.note_board_failure(key,board)
                    self.retry_at[key] = timestamp + 10

    def run(self, stopped, initial_sync=None):
        if initial_sync is not None:
            initial_sync.wait()
        wake = self.db.availability_changed
        print("Now / Ovn 名单自动更新已启动", flush=True)
        audited_receipts = False
        archived_day = None
        while not stopped.is_set():
            wake.clear()
            try:
                now = datetime.now(MYT)
                day = duty_day(now)
                if day != archived_day:
                    self.db.archive_past_signals(day)
                    self.db.restore_paid_dispatch_receipts(day)
                    self.db.restore_future_room_slots(now)
                    self.db.restore_early_bookings(now)
                    archived_day = day
                self.refresh(now, stopped)
                if not audited_receipts and day.isoformat() == "2027-01-02":
                    with self.db._lock:
                        boards = self.db._db.execute("""SELECT kind,pages FROM live_availability
                            WHERE kind IN ('ovnbook','ovn','list:920','now')""").fetchall()
                        for kind, pages in boards:
                            lines = [line for page in json.loads(pages) for line in page[1].splitlines()]
                            listed = any(re.search(r"(?<!\d)920(?!\d)", line) for line in lines)
                            detail = ("paid" if any("BANK RM840" in line for line in lines) else "unpaid") if kind=="ovnbook" else ""
                            print(f"OVN receipt board 920 {kind} listed={listed} {detail}",flush=True)
                    code="900"
                    with self.db.read_snapshot():
                        intake=self.db._db.execute("""SELECT body FROM booking_intake WHERE day=? AND source='room'
                            AND chat=? AND code=?""",(day.isoformat(),self.db.get_route(code),code)).fetchall()
                        orders=sum(bool(_DRIVER_COLLECTION.fullmatch(row[0].strip())) for row in intake)
                        reader=self.report_user_id or self.owner
                        msg={"chat":{"id":reader,"type":"private"},"from":{"id":reader},"message_id":0}
                        bot=BookingBot(self.db,self.client,self.owner,self.username,clock=lambda:now,
                                       report_user_id=self.report_user_id)
                        for kind in ("ovnbook","ovn","list","now"):
                            pages=bot.board_pages(msg,kind,code if kind=="list" else "")
                            bodies=[page[0] if isinstance(page,tuple) else page for page in pages]
                            relevant=[body for body in bodies if re.search(r"(?<!\d)900(?!\d)",body)]
                            state=( _board_states(list(enumerate(bodies))).get(code) if kind=="now" else
                                any(_PAID_OVN_WAIT in body for body in relevant))
                            lines=[line for body in relevant for line in body.splitlines() if code in line or "booking (OVN)" in line]
                            if kind=="ovnbook":
                                booked=[o for o in self.db.overnight_orders(day) if code in o.codes]
                                lines=[(o.slot_label or _slot_range(datetime.fromtimestamp(o.start,MYT),datetime.fromtimestamp(o.end,MYT),day),
                                        str(o.total),"BANK" in o.service) for o in booked]
                            print(f"OVN native audit code={code} originals={orders} {kind} pending={state} rows={lines}",flush=True)
                    audited_receipts = True
            except Exception:
                log.exception("Now / Ovn 名单刷新失败，将重试。")
            now = datetime.now(MYT).timestamp()
            deadlines = [60 - now % 60]
            with self.db._lock:
                due = self.db._db.execute("""SELECT min(at) FROM (
                    SELECT coalesce(w.answer_by,max(w.retry_at,w.follow_up)) AS at FROM booking_waits w
                    JOIN bookings b ON b.id=w.booking_id JOIN routes r ON r.code=b.code AND r.target=w.chat
                    UNION ALL SELECT ends FROM mirror_wait_intervals WHERE day=? AND ends>?)
                    WHERE at>?""",(duty_day(datetime.fromtimestamp(now, MYT)).isoformat(),now,now)).fetchone()[0]
            if due is not None:
                deadlines.append(due-now)
            with self.lock:
                deadlines.extend(t - now for t in (*self.retry_at.values(), self.flood_until) if t > now)
            if not stopped.is_set():
                wake.wait(max(0.2, min(deadlines)))


class _MessageSender:
    """Route replies to their forum topic without changing the target work group."""
    def __init__(self, client, message, boards):
        self.message = message
        self.boards = boards
        self.client = client
        self.chat = message["chat"]["id"]
        self.topic = message.get("message_thread_id") if message.get("is_topic_message") else None

    def publish_board(self, kind, duration, texts):
        self.boards.publish(self.message, kind, duration, texts)

    def send(self, chat_id, text, reply_to=None, *, preformatted=False, reply_markup=None):
        options = {}
        if preformatted:
            options["preformatted"] = True
        if reply_markup is not None:
            options["reply_markup"] = reply_markup
        if self.topic and chat_id == self.chat and reply_to is not None:
            options["message_thread_id"] = self.topic
        return self.client.send(chat_id, text, reply_to=reply_to, **options)


class _PreparedBookingUpdate:
    """Replies and handler ownership for a Telegram update processed in order."""
    def __init__(self):
        self.consume = False
        self.board = None
        self.replies = []

    def send(self, chat_id, text, **options):
        self.replies.append((chat_id, text, options))

    def publish_board(self, kind, duration, texts):
        self.board = (kind, duration, texts)

    def flush(self, sender):
        if self.board is not None:
            board, self.board = self.board, None
            sender.publish_board(*board)
        replies, self.replies = self.replies, []
        for chat_id, text, options in replies:
            try:
                sender.send(chat_id, text, **options)
            except (SendRejected, SendUncertain):
                log.warning("预约回执未确认。")
                break


def install(bot, owner_id=None):
    """Register on the host bot using its existing owner ID and Telegram receiver."""
    db_path = os.environ.get("BOOKING_DB", "").strip()
    owner_text = str(owner_id if owner_id is not None else os.environ.get("OWNER_ID", "")).strip()
    if not db_path or not Path(db_path).is_absolute():
        log.warning("预约未启用，请将 BOOKING_DB 设为持久磁盘上数据库文件的绝对路径。")
        return None
    if not re.fullmatch(r"[0-9]{1,19}", owner_text) or int(owner_text) == 0:
        log.warning("预约未启用，请检查传入的 OWNER_ID 是否为负责人的 Telegram 数字 ID。")
        return None
    owner = int(owner_text)
    viewer = os.environ.get("OVNBOOK_USER_ID", "").strip()
    report_user_id = int(viewer) if re.fullmatch(r"[1-9][0-9]{0,15}", viewer) else None
    try:
        from telebot.handler_backends import ContinueHandling
    except ImportError:
        log.warning("预约未启用，请检查项目的 pyTelegramBotAPI 依赖版本。")
        return None
    try:
        username = bot.get_me().username.lower().lstrip("@")
        client = Telegram(bot.token)
    except Exception:
        log.warning("预约未启用，暂时无法取得机器人资料。请核对 Telegram 连接后重新部署。")
        return None
    try:
        db = Ledger(db_path)
    except (OSError, sqlite3.Error, ValueError):
        log.warning("预约未启用，无法打开预约数据库。请核对持久磁盘的挂载路径和写入权限。")
        return None

    db.replay_room_receipts("2027-01-02", "920", "19:49", "22:57")

    baseline = os.environ.get("CONFIRMED_SHIFT_BASELINE")
    if baseline:
        try:
            payload = json.loads(baseline)
            day = date.fromisoformat(payload["day"])
            if day == duty_day(datetime.now(MYT)):
                count = db.restore_shift_baseline(day, payload["shifts"])
                print(f"Confirmed room shifts restored: {count}/{len(payload['shifts'])}", flush=True)
        except (KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, MorningFormatError):
            log.warning("无法恢复指定营业日的排班，继续读取编号群。")

    if callable(getattr(bot,"callback_query_handler",None)):
        @bot.callback_query_handler(func=lambda q: bool(re.fullmatch(r"cc:\d+:\d+",q.data or "")))
        def confirm_cc(query):
            msg = query.message
            if not (msg and msg.chat.type=="private" and msg.chat.id==owner and query.from_user.id==owner):
                bot.answer_callback_query(query.id,"仅负责人可处理。")
                return
            _,case,choice = query.data.split(":")
            result = db.resolve_cc_trial(int(case),int(choice),datetime.now(MYT))
            bot.answer_callback_query(query.id,result)
            if result.startswith(("已取消","已保留")):
                bot.edit_message_text(result,chat_id=owner,message_id=msg.message_id)

    def match(message, edited=False):
        prepared = getattr(message, "_prepared_booking", None)
        if prepared is not None:
            return prepared.consume
        data = message.json
        text = (data.get("text") or "").strip()
        if not text or data.get("from", {}).get("is_bot") and not data.get("sender_chat"):
            return False
        if (not edited and text == "更新" and (group(data) or can_view_overnight_orders(data, owner, report_user_id))
                and _replied_board_kind(data, username)):
            return True
        if _OVN_QUESTION.fullmatch(text):
            return not edited and (group(data) or can_view_overnight_orders(data, owner, report_user_id))
        if text.lower() in ("cc", "取消"):
            return False  # The work observer handles replies; let the translator see the message.
        chat = data["chat"]
        private = chat["type"] == "private"
        is_group = chat["type"] in {"group", "supergroup"}
        source = is_group and db.is_source(chat["id"], source_topic(data))
        is_owner = data.get("from", {}).get("id") == owner and not data.get("sender_chat")
        if edited and source and db.has_work_confirmation(chat["id"], data["message_id"]):
            return False
        if edited and source and db.lookup(chat["id"], data["message_id"]):
            return True
        if text.startswith("/"):
            if edited:
                return False
            cmd, _, recipient = text.split(None, 1)[0].lower().partition("@")
            if recipient and recipient != username:
                return False
            if cmd in {"/sp", "/unsp", "/ovnfeed"}:
                return is_owner and _direct_worker_author(data)
            if cmd == "/cctest":
                return can_view_overnight_orders(data, owner, report_user_id)
            if cmd == "/review":
                return can_view_overnight_orders(data, owner, report_user_id) and _direct_worker_author(data)
            if cmd == "/ovnbook":
                return can_view_overnight_orders(data, owner, report_user_id)
            if cmd in {"/now", "/ovn", "/ovndates", "/times", "/list"}:
                return is_group or can_view_overnight_orders(data, owner, report_user_id)
            if cmd == "/agenda":
                return source or (private and is_owner)
            if cmd == "/id":
                return private
            if cmd == "/duty":
                return is_owner and (private or source)
            if cmd == "/record":
                if is_owner and source:
                    return True
                return (is_group and db.is_destination(chat["id"]) and _can_record_work_reply(data, owner)
                        and (is_owner or len(text.split()) == 1))
            return bool(is_owner and (private and cmd in OWNER_PRIVATE or is_group and cmd in OWNER_GROUP))
        if not source:
            return False
        try:
            order = parse_order(text, datetime.fromtimestamp(data["date"], MYT))
            return order is not None and (order.overnight or db.get_route(order.code) != chat["id"])
        except OrderError:
            # Ordinary chat like "meet 5pm tomorrow" belongs to the translator.
            # A malformed order headed by a registered code can be corrected in SP.
            if _passive_sp_order(data, text):
                return False
            target = db.get_route(text.split(None, 1)[0])
            return target is not None and target != chat["id"]

    boards = _LiveAvailabilityBoards(db, client, owner, username, report_user_id)

    def handler_for(message):
        return BookingBot(db, _MessageSender(client, message.json, boards), owner, username,
                          report_user_id=report_user_id)

    roster_content = ["text", "photo", "video", "animation", "document", "pinned_message"]

    initial_sync = threading.Event()
    process_updates = getattr(bot, "process_new_updates", None)
    polling = getattr(bot, "infinity_polling", None)
    if callable(polling):
        def poll_with_live_boards(*args, **kwargs):
            stopped = threading.Event()

            initial_sync.clear()
            if not callable(process_updates):
                initial_sync.set()
            live_thread = threading.Thread(target=boards.run, args=(stopped, initial_sync),
                                           name="booking-now-boards", daemon=True)

            def stop_worker():
                stopped.set()
                initial_sync.set()
                db.availability_changed.set()
                live_thread.join()
                translations.join(timeout=5)

            with db._lock:
                if db._closing:
                    raise RuntimeError("预约数据库已关闭。")
                live_thread.start()
                translations = threading.Thread(target=db.run_shift_translations,args=(stopped,),daemon=True,
                                                name="booking-shift-translations")
                translations.start()
                db._stop_board_worker = stop_worker
            try:
                return polling(*args, **kwargs)
            finally:
                stop_worker()
                with db._lock:
                    db._stop_board_worker = None
        bot.infinity_polling = poll_with_live_boards

    def observe_group_message(message, edited=False):
        try:
            handler = handler_for(message)
            prepared = getattr(message, "_prepared_booking", None)
            if prepared is None:
                handler.observe_morning(message.json)
                handler.observe_work_order(message.json, edited=edited)
            else:
                prepared.flush(handler.tg)
        except Exception as error:
            log.exception("群内登记同步失败（%s）。", type(error).__name__)
        # A roster may contain photos also needed by the existing forwarder.
        return ContinueHandling()

    bot.message_handler(content_types=roster_content, func=lambda m: True)(observe_group_message)
    bot.edited_message_handler(content_types=roster_content, func=lambda m: True)(lambda m: observe_group_message(m, edited=True))

    def handle_booking(message, edited=False):
        if getattr(message, "_prepared_booking", None) is None:
            handler = handler_for(message)
            action = handler.on_edit if edited else handler.handle
            action(message.json)

    bot.message_handler(content_types=["text"], func=match)(handle_booking)
    bot.edited_message_handler(content_types=["text"], func=lambda m: match(m, edited=True))(
        lambda m: handle_booking(m, edited=True))

    # TeleBot hands message handlers to its worker pool. Bookings and query snapshots
    # must observe Telegram's update order before translations or network sends begin.
    if callable(process_updates):
        def ordered_updates(updates):
            for update in sorted(updates, key=lambda u: u.update_id):
                message = getattr(update, "message", None)
                edited = message is None
                if edited:
                    message = getattr(update, "edited_message", None)
                if message is None or getattr(message, "content_type", "text") not in roster_content:
                    continue
                data = dict(message.json, _update_id=update.update_id)
                prepared = _PreparedBookingUpdate()
                try:
                    if not edited and group(data) and data.get("date"):
                        # A room's wait at the exact deadline belongs to the expiring booking.
                        if _ROOM_WAIT.fullmatch((data.get("text") or "").strip()):
                            db.room_wait_update(data,(data.get("text") or "").strip())
                        db.release_no_shows(datetime.fromtimestamp(data["date"], MYT))
                    read_cmd = (data.get("text") or "").lower().split("@", 1)[0].split()
                    query_clock = None
                    if read_cmd and read_cmd[0] in ("/now", "/ovn", "/ovndates", "/times", "/ovnbook", "/list", "/review", "/cctest"):
                        posted = datetime.fromtimestamp(data["date"], MYT)
                        query_clock = lambda when=posted: when
                    handler = BookingBot(db, prepared, owner, username, clock=query_clock, report_user_id=report_user_id)
                    handler.observe_morning(data)
                    observed = handler.observe_work_order(data, edited=edited)
                    prepared.consume = match(message, edited=edited)
                    if prepared.consume and not observed:
                        action = handler.on_edit if edited else handler.handle
                        action(data, observed=True)
                except Exception:
                    log.exception("按消息顺序处理预约失败。")
                    if data.get("text") and group(data) and db.is_destination(data["chat"]["id"]):
                        prepared.send(data["chat"]["id"], "这条消息未能核实，请负责人检查预约记录。" if data["text"].startswith("/") else
                                      "I could not verify this message. Please ask the person in charge to check the booking record.",
                                      reply_to=data["message_id"])
                message._prepared_booking = prepared
            result = process_updates(updates)
            # TeleBot polls in batches of up to 100 and dispatches empty batches too.
            # Apply queued check-ins before the board can expire bookings against wall time.
            if len(updates) < 100:
                initial_sync.set()
            return result
        bot.process_new_updates = ordered_updates

    if db.numeric_checkin_scopes:
        bound = sum(db.work_codes(chat) == [code] for code, chat, _ in db.numeric_checkin_scopes)
        print(f"纯数字签到：已匹配 {bound}/{len(db.numeric_checkin_scopes)} 条私有绑定", flush=True)
    print("预约模块已启用 /now", flush=True)
    return db
