"""Telegram, Пачка и календарь без сети: python3 tests/test_chats.py."""

import asyncio
import http.client
import json
import os
import sys
import types
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
os.environ.update(TELEGRAM_DAY_KEY="tk", PACHCA_DAY_KEY="pk", MAIL_ACME_USER="me@acme.dev", MAIL_ACME_PASS="x")
proposed = []


async def propose(ctx, tool, payload, summary):
    proposed.append((tool, payload, summary))
    return {"action_id": 1}

sys.modules["actions"] = types.SimpleNamespace(EXECUTORS={}, REPLIES={}, propose=propose)
import gateway  # noqa: E402
from adapters import calendar, pachca, telegram  # noqa: E402

DAY = {"agent": "day", "perms": {"calendar": {"accounts": ["acme"], "write": ["acme"]}}}


def raises(exc, fn):
    try:
        fn()
    except exc as e:
        return str(e)
    raise AssertionError(f"ждали {exc}")


# Ключ — по имени агента, чужому агенту доступа нет.
assert gateway.key("day", "PACHCA") == "pk"
assert "TELEGRAM_SHOP_DEV_KEY" in raises(gateway.Denied, lambda: gateway.key("shop-dev", "TELEGRAM"))

# Telegram: чат в карточке — по данным сервиса.
calls = []
telegram._api = lambda agent, path, data=None: calls.append((path, data)) or [{"chat": "Иван"}]
asyncio.run(telegram.propose_telegram(DAY, {"chat": 5, "text": " ок ", "why": "w"}))
assert proposed.pop() == ("send_telegram", {"chat": 5, "text": "ок", "why": "w", "reply_to": 0}, "в Telegram → Иван")
asyncio.run(telegram._send({"agent": "day", "payload": {"chat": 5, "text": "ок"}}))
assert calls[-1] == ("/send/5", {"text": "ок"})
# Ответил ли человек сам: в личке — любое своё после вопроса, в группе — только ответ на него.
telegram._api = lambda agent, path, data=None: [{"out": True, "text": "а", "reply_to": None}, {"out": True, "text": "б", "reply_to": 7},
                                                {"out": False, "text": "в", "reply_to": 7}]
assert telegram._replies("day", {"chat": 5, "reply_to": 7}) == ["а", "б"] and telegram._replies("day", {"chat": -5, "reply_to": 7}) == ["б"]
assert telegram._replies("day", {"chat": 5, "reply_to": 0}) == []


# Пачка: обрыв чтения повторяется, таймаут отправки — нет.
class Conn:
    fail, sent = [], 0

    def request(self, method, path, body, head):
        Conn.sent += 1
        if Conn.fail:
            raise Conn.fail.pop(0)

    def getresponse(self):
        return types.SimpleNamespace(status=200, read=lambda: b'{"data": {"id": 1}}')

    def close(self):
        pass

pachca._connect = Conn
Conn.fail = [TimeoutError()]
assert pachca._api("day", "/profile") == {"id": 1} and Conn.sent == 2
Conn.fail, Conn.sent = [TimeoutError()], 0
assert "могло уйти" in raises(RuntimeError, lambda: pachca._api("day", "/messages", {"m": 1})) and Conn.sent == 1
Conn.fail, Conn.sent = [http.client.RemoteDisconnected()], 0
assert pachca._api("day", "/messages", {"m": 1}) == {"id": 1} and Conn.sent == 2

DATA = {"/threads/9": {"message_chat_id": 3, "message_id": 4}, "/chats/3": {"name": "awg", "personal": False},
        "/messages/4": {"content": "Статус"}, "/chats/8": {"name": "", "personal": True, "member_ids": [1, 2]},
        "/profile": {"id": 1}, "/users/2": {"first_name": "Аня", "last_name": "К"}}
pachca._api = lambda agent, path, data=None: calls.append((path, data)) or DATA.get(path)
asyncio.run(pachca.propose_pachca(DAY, {"thread": 9, "text": "ок"}))
assert proposed.pop()[2] == "в Пачку → awg, тред «Статус»"
asyncio.run(pachca.propose_pachca(DAY, {"chat": 8, "reply_to": 7, "text": "ок"}))
_, p, title = proposed.pop()
assert title == "в Пачку → Аня К, личка", title
asyncio.run(pachca._send({"agent": "day", "payload": p}))
assert calls[-1][1]["message"] == {"entity_type": "discussion", "entity_id": 8, "content": "ок", "parent_message_id": 7}
said = lambda i, u, text, to=None: {"id": i, "user_id": u, "content": text, "parent_message_id": to}
DATA |= {"/threads/9": {"chat_id": 30}, "/messages/7": {"thread": {"chat_id": 31}},
         "/messages?chat_id=30&per=50": [said(6, 1, "до"), said(8, 1, "в треде"), said(9, 2, "чужое")],
         "/messages?chat_id=31&per=50": [said(10, 1, "под вопросом")],
         "/messages?chat_id=8&per=50": [said(11, 1, "в личке")],
         "/messages?chat_id=3&per=50": [said(12, 1, "о другом"), said(13, 1, "ответ", 7)]}
R = lambda **p: pachca._replies("day", {"chat": 0, "thread": 0, "reply_to": 7, **p})
assert (R(thread=9), R(chat=8), R(chat=3), R(chat=8, reply_to=0)) == (["в треде"], ["в личке"], ["ответ", "под вопросом"], [])

# Календарь: повторы, перенос одной встречи, отказ, приглашение.
ev = lambda uid, start, end, *more: "\r\n".join(["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261201T000000Z", f"DTSTART:{start}",
                                                 f"DTEND:{end}", f"SUMMARY:{uid}", *more, "END:VEVENT"])
ics = lambda *e: "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:x", *e, "END:VCALENDAR", ""]).encode()
ME = "ATTENDEE;PARTSTAT={}:mailto:me@acme.dev"
daily = [ev("daily", "20261221T111500Z", "20261221T113000Z", "RRULE:FREQ=DAILY;COUNT=5", ME.format("ACCEPTED")),
         ev("daily", "20261223T140000Z", "20261223T141500Z", "RECURRENCE-ID:20261223T111500Z", ME.format("NEEDS-ACTION"))]
CAL = ics(*daily, ev("no", "20261222T100000Z", "20261222T110000Z", ME.format("DECLINED")),
          ev("call", "20261222T090000Z", "20261222T100000Z", "DESCRIPTION:https://meet.google.com/abc", ME.format("NEEDS-ACTION")))
at = lambda s: datetime.fromisoformat(s)
got = calendar.events(CAL, "me@acme.dev", at("2026-12-22T00:00+00:00"), at("2026-12-24T00:00+00:00"))
assert [(e["uid"], e["start"][5:16]) for e in got] == [("call", "12-22T09:00"), ("daily", "12-22T11:15"), ("daily", "12-23T14:00")], got
assert got[0]["my_status"] == "NEEDS-ACTION" and got[0]["url"] == "https://meet.google.com/abc"
assert got[2]["id"].endswith("2026-12-23T11:15:00+00:00")  # перенос узнаётся: id — по исходному времени

store = {"call": ics(ev("call", "20261222T090000Z", "20261222T100000Z", ME.format("NEEDS-ACTION"))), "daily": ics(*daily)}


def dav(account, uid="", method="GET", cal=None):
    if method == "PUT":
        store[uid] = cal.to_ical()
    return store.pop(uid) if method == "DELETE" else store[uid]

calendar._dav = dav
edit = lambda ctx=DAY, **a: asyncio.run(calendar.edit_calendar(ctx, {"account": "acme", **a}))
edit(uid="call", accept=True)
assert b"PARTSTAT=ACCEPTED" in store["call"] and b"SUMMARY:call" in store["call"]
edit(uid="daily", accept=True)
assert b"NEEDS-ACTION" not in store["daily"]
edit(uid="call", start="2026-12-22T15:00:00+03:00", end="2026-12-22T16:00:00+03:00")
assert b"DTSTART:20261222T120000Z" in store["call"], store["call"]
uid = edit(title="Созвон", start="2026-12-28T12:00:00+03:00", end="2026-12-28T12:30:00+03:00")["saved"]
assert "SUMMARY:Созвон".encode() in store[uid] and b"DTSTART:20261228T090000Z" in store[uid]
assert "приглашения нет" in raises(ValueError, lambda: edit(uid=uid, accept=True))
assert "повторяющееся" in raises(ValueError, lambda: edit(uid="daily", title="x"))
assert "смещение" in raises(ValueError, lambda: edit(uid="call", start="2026-12-22T15:00:00"))
assert "нужен uid" in raises(ValueError, lambda: edit(delete=True))
edit(uid=uid, delete=True)
assert uid not in store
raises(gateway.Denied, lambda: edit({"agent": "x", "perms": {"calendar": {"accounts": ["acme"]}}}, title="t"))
json.dumps(got)
print("ok")
