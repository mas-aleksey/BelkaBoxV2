"""Telegram человека, Пачка и календарь: инструменты через Gateway, сервисы — свои HTTP-серверы."""

import asyncio
import json

import box
from aiohttp import web

import actions
import gateway
from adapters import calendar, pachca, telegram  # noqa: F401

box.agent("w", "day")
box.agent("w", "shop-dev")
box.write("w/workspace.yaml", "title: W\n")
box.write("w/keys.env", "TELEGRAM_DAY_KEY=tk\nPACHCA_DAY_KEY=pk\nMAIL_ACME_USER=me@acme.dev\nMAIL_ACME_PASS=x\n")

SENT = []  # что ушло в чаты: (путь, тело)
TG = {}  # чат → сообщения
PACHCA = {}  # путь → data
BROKEN = []  # что сделать с ближайшим запросом к Пачке: drop — закрыть не ответив, half — оборвать ответ
SEEN = []  # запросы к Пачке
ICS = {}  # uid → событие; "" — весь календарь


async def tg_messages(r):
    assert r.headers["Authorization"] == "Bearer tk"
    after = int(r.query.get("min_id", 0))
    return web.json_response([m for m in TG.get(int(r.match_info["chat"]), []) if m["id"] > after])


async def tg_send(r):
    SENT.append((r.path, await r.json()))
    return web.json_response({})


async def pachca_api(r):
    assert r.headers["Authorization"] == "Bearer pk"
    path = r.path_qs.removeprefix("/api/shared/v1")
    SEEN.append(path)
    match BROKEN.pop(0) if BROKEN else "":
        case "drop":
            r.transport.close()
        case "half":
            w = web.StreamResponse(headers={"Content-Length": "100"})
            await w.prepare(r)
            await w.write(b"{")
            r.transport.close()
            return w
    if r.method == "POST":
        SENT.append((path, (await r.json())["message"]))
    return web.json_response({"data": PACHCA.get(path)})


async def dav(r):
    uid = r.match_info["file"].removesuffix(".ics")
    if r.method == "PUT":
        ICS[uid] = await r.read()
    return web.Response(body=ICS.pop(uid) if r.method == "DELETE" else ICS[uid])

box.routes += [web.get("/telegram/messages/{chat}", tg_messages), web.post("/telegram/send/{chat}", tg_send),
               web.route("*", "/api/shared/v1/{p:.*}", pachca_api), web.route("*", "/calendar/dav/me@acme.dev/events/{file:.*}", dav)]


async def telegram_(call):
    TG[5] = [{"id": 1, "chat": "Иван", "text": "вопрос", "out": False}]
    assert "вопрос" in (await call("read_telegram", chat=5))[1]
    TG[5] += [{"id": 8, "chat": "Иван", "out": False, "text": "ещё", "reply_to": 7}]
    TG[-5] = [{"id": 9, "chat": "Группа", "out": True, "text": "о другом", "reply_to": None}]
    # Человек молчал: карточка с именем чата от сервиса, после «да» уходит текст.
    for chat in (5, -5):
        await call("propose_telegram", chat=chat, text=" ок ", reply_to=7)
        row = (await actions.q("SELECT * FROM pending_actions ORDER BY id DESC LIMIT 1"))[0]
        assert row["summary"] == ("в Telegram → Иван" if chat == 5 else "в Telegram → Группа"), row
        assert await actions.execute(row) == "выполнено" and SENT.pop() == (f"/telegram/send/{chat}", {"text": "ок"})
    # Ответил сам: в личке — любым сообщением после вопроса, в группе — ответом на него.
    TG[5] += [{"id": 10, "chat": "Иван", "out": True, "text": "сам", "reply_to": None}]
    TG[-5] += [{"id": 10, "chat": "Группа", "out": True, "text": "сам", "reply_to": 7}]
    for chat in (5, -5):
        assert "уже ответил" in (await call("propose_telegram", chat=chat, text="ещё раз", reply_to=7))[1]


async def pachca_(call):
    PACHCA.update({"/profile": {"id": 1}, "/users/2": {"first_name": "Аня", "last_name": "К"}, "/messages/4": {"content": "Статус"},
                   "/threads/9": {"message_chat_id": 3, "message_id": 4, "chat_id": 30}, "/messages/7": {"thread": {"chat_id": 31}},
                   "/chats/3": {"name": "awg", "personal": False}, "/chats/8": {"name": "", "personal": True, "member_ids": [1, 2]},
                   **{f"/messages?chat_id={c}&per=50": [] for c in (3, 8, 30, 31)}})
    for where, title, sent in (({"thread": 9}, "в Пачку → awg, тред «Статус»", {"entity_type": "thread", "entity_id": 9}),
                               ({"chat": 8}, "в Пачку → Аня К, личка", {"entity_type": "discussion", "entity_id": 8, "parent_message_id": 7})):
        await call("propose_pachca", text="ок", reply_to=7, **where)
        row = (await actions.q("SELECT * FROM pending_actions ORDER BY id DESC LIMIT 1"))[0]
        assert row["summary"] == title, row
        assert await actions.execute(row) == "выполнено" and SENT.pop() == ("/messages", {**sent, "content": "ок"})
    # Ответил сам: в треде и личке — любым сообщением после вопроса, в общем чате — ответом на него или в треде под ним.
    said = lambda i, u, to=None: {"id": i, "user_id": u, "content": f"с{i}", "parent_message_id": to}
    for where, chat, no, yes in (({"thread": 9}, 30, [said(6, 1), said(8, 2)], said(9, 1)), ({"chat": 8}, 8, [said(6, 1)], said(9, 1)),
                                 ({"chat": 3}, 3, [said(12, 1)], said(13, 1, 7)), ({"chat": 3}, 31, [], said(14, 1))):
        key = f"/messages?chat_id={chat}&per=50"
        for PACHCA[key], want in ((no, "pending"), ([*no, yes], "answered"), ([], "pending")):
            got = json.loads((await call("propose_pachca", text="ещё", reply_to=7, **where))[1])
            assert got["status"] == want, (where, chat, want, got)
    # Чтение при обрыве повторяется; отправка — только если сервер закрыл соединение, не ответив.
    PACHCA["/messages"] = {}
    row = (await actions.q("SELECT * FROM pending_actions ORDER BY id DESC LIMIT 1"))[0]
    row["payload"]["reply_to"] = 0
    for how, tries, note in (("drop", 2, "выполнено"), ("half", 1, "ошибка: Пачка не ответила, сообщение могло уйти — проверь чат")):
        BROKEN[:], SEEN[:] = [how], []
        assert (await call("read_pachca", path="/profile"))[1] == '{"id": 1}' and len(SEEN) == 2, SEEN
        BROKEN[:], SEEN[:] = [how], []
        assert await actions.execute(row) == note and len(SEEN) == tries, (how, SEEN)


async def calendar_(call):
    ev = lambda uid, start, end, *more: "\r\n".join(["BEGIN:VEVENT", f"UID:{uid}", "DTSTAMP:20261201T000000Z", f"DTSTART:{start}",
                                                     f"DTEND:{end}", f"SUMMARY:{uid}", *more, "END:VEVENT"])
    ics = lambda *e: "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:x", *e, "END:VCALENDAR", ""]).encode()
    me = "ATTENDEE;PARTSTAT={}:mailto:me@acme.dev"
    day = lambda n, t: f"{calendar.datetime.now(calendar.UTC) + calendar.timedelta(days=n):%Y%m%d}T{t}00Z"
    # Повторы развёрнуты, перенос одной встречи виден на новом времени, отклонённого нет.
    daily = [ev("daily", day(1, "1115"), day(1, "1130"), "RRULE:FREQ=DAILY;COUNT=5", me.format("ACCEPTED")),
             ev("daily", day(2, "1400"), day(2, "1415"), f"RECURRENCE-ID:{day(2, '1115')}", me.format("NEEDS-ACTION"))]
    call_ = ev("call", day(1, "0900"), day(1, "1000"), "DESCRIPTION:https://meet.google.com/abc", me.format("NEEDS-ACTION"))
    ICS.update({"": ics(*daily, ev("no", day(1, "1000"), day(1, "1100"), me.format("DECLINED")), call_), "call": ics(call_), "daily": ics(*daily)})
    got = json.loads((await call("read_calendar", account="acme", days=3))[1])
    assert [(e["uid"], e["start"][11:16]) for e in got][:3] == [("call", "09:00"), ("daily", "11:15"), ("daily", "14:00")], got
    assert got[0]["my_status"] == "NEEDS-ACTION" and got[0]["url"] == "https://meet.google.com/abc"
    assert "11:15:00" in got[2]["id"]  # id — по исходному времени: перенос узнаётся

    async def edit(**a):
        err, text = await call("edit_calendar", account="acme", **a)
        return text if err else json.loads(text)
    await edit(uid="call", accept=True)
    await edit(uid="daily", accept=True)
    assert b"PARTSTAT=ACCEPTED" in ICS["call"] and b"SUMMARY:call" in ICS["call"] and b"NEEDS-ACTION" not in ICS["daily"]
    uid = (await edit(title="Созвон", start="2026-12-28T12:00:00+03:00", end="2026-12-28T12:30:00+03:00"))["saved"]
    assert "SUMMARY:Созвон".encode() in ICS[uid] and b"DTSTART:20261228T090000Z" in ICS[uid]
    await edit(uid=uid, start="2026-12-22T15:00:00+03:00", end="2026-12-22T16:00:00+03:00")
    assert b"DTSTART:20261222T120000Z" in ICS[uid], ICS[uid]
    for why, bad in (("приглашения нет", {"uid": uid, "accept": True}), ("повторяющееся", {"uid": "daily", "title": "x"}),
                     ("смещение", {"uid": "call", "start": "2026-12-22T15:00:00"}), ("нужен uid", {"delete": True})):
        assert why in await edit(**bad), bad
    await edit(uid=uid, delete=True)
    assert uid not in ICS


async def test():
    await box.network()
    await gateway.start()
    await actions.init()
    token = gateway.issue("day", {"telegram": {}, "pachca": {}, "calendar": {"accounts": ["acme"], "write": ["acme"]}})
    call = lambda name, **a: box.tool(token, name, **a)
    await telegram_(call)
    await pachca_(call)
    await calendar_(call)
    # Ключ — по имени агента: у другого доступа нет. Права на запись в календарь — отдельно.
    other = gateway.issue("shop-dev", {"telegram": {}, "calendar": {"accounts": ["acme"]}})
    err, text = await box.tool(other, "read_telegram", chat=5)
    assert err and "TELEGRAM_SHOP_DEV_KEY" in text, text
    err, text = await box.tool(other, "edit_calendar", account="acme", title="t")
    assert err and "calendar.write" in text, text

box.run(test)
