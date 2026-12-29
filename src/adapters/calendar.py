"""Календарь Google по CalDAV: читать события, принять, создать, изменить, удалить.

Вход — ящик из `mail.BOXES`, тот же пароль приложения. Права: `calendar.accounts` — читать,
`calendar.write` — менять. Изменения обратимы, поэтому идут без одобрения, когда write выдан.
"""

import asyncio
import base64
import re
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

import agents
import gateway
from adapters import mail
from gateway import require

TZ = ZoneInfo(agents.TZ)


def _dav(account: str, uid: str = "", method: str = "GET", cal: icalendar.Calendar | None = None) -> bytes:
    a = mail.BOXES[account]
    url = f"https://www.google.com/calendar/dav/{a['user']}/events/" + (urllib.parse.quote(uid, safe="") + ".ics" if uid else "")
    r = urllib.request.Request(url, cal and cal.to_ical(), method=method, headers={
        "Authorization": "Basic " + base64.b64encode(f"{a['user']}:{a['pass']}".encode()).decode(),
        "Content-Type": "text/calendar; charset=utf-8"})
    with urllib.request.urlopen(r, timeout=30) as x:
        return x.read()


def mine(e, user: str) -> list:
    """Мои записи в списке участников события."""
    att = e.get("ATTENDEE", [])
    return [a for a in (att if isinstance(att, list) else [att]) if str(a).lower() == f"mailto:{user.lower()}"]


def events(ics: bytes, user: str, start: datetime, end: datetime) -> list[dict]:
    """События за период по времени начала, повторы развёрнуты; без отменённых, отклонённых и на весь день."""
    out = []
    for e in recurring_ical_events.of(icalendar.Calendar.from_ical(ics)).between(start, end):
        s, my = e["DTSTART"].dt, [a.params.get("PARTSTAT") for a in mine(e, user)]
        if not isinstance(s, datetime) or e.get("STATUS") == "CANCELLED" or "DECLINED" in my:
            continue
        orig = e.get("RECURRENCE-ID")
        text = f"{e.get('LOCATION', '')} {e.get('DESCRIPTION', '')}"
        out.append({"uid": str(e["UID"]), "id": f"{e['UID']}|{(orig.dt if orig else s).astimezone(UTC).isoformat()}",
                    "start": s.astimezone(TZ).isoformat(), "end": e.end.astimezone(TZ).isoformat(),
                    "title": str(e.get("SUMMARY", "без названия")), "url": next(iter(re.findall(r"https://[^\s<>\"]+", text)), ""),
                    "organizer": str(e.get("ORGANIZER", "")).removeprefix("mailto:"), "my_status": my[0] if my else None})
    return sorted(out, key=lambda x: x["start"])


@gateway.tool("calendar", "События календаря, время лиссабонское. my_status NEEDS-ACTION — приглашение без ответа.",
              {"account": {"type": "string"}, "days": {"type": "integer", "description": "вперёд от сейчас, по умолчанию 7"}})
async def read_calendar(ctx: dict, args: dict) -> list:
    account, now = str(args["account"]), datetime.now(TZ)
    require(ctx, "calendar", "accounts", account)
    ics = await asyncio.to_thread(_dav, account)
    return events(ics, mail.BOXES[account]["user"], now, now + timedelta(days=args.get("days") or 7))


def moment(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    if not d.tzinfo:
        raise ValueError(f"{s}: нужно смещение, например 2026-12-28T12:00:00+03:00")
    return d.astimezone(UTC)


def change(cal: icalendar.Calendar, user: str, args: dict) -> icalendar.Calendar:
    """accept — принять, серию целиком; остальное — новые значения полей."""
    evs = cal.walk("VEVENT")
    if args.get("accept"):
        if not (me := [a for e in evs for a in mine(e, user)]):
            raise ValueError("приглашения нет: в участниках события нет владельца календаря")
        for a in me:
            a.params["PARTSTAT"] = "ACCEPTED"
    new = {k: v for k, v in (("SUMMARY", args.get("title")), ("LOCATION", args.get("location")),
                             ("DTSTART", args.get("start") and moment(args["start"])),
                             ("DTEND", args.get("end") and moment(args["end"]))) if v}
    if new and (len(evs) > 1 or "RRULE" in evs[0]):  # ponytail: одну встречу серии менять не умеет
        raise ValueError("повторяющееся событие: время и название меняет человек или организатор")
    for k, v in new.items():
        evs[0].pop(k, None)
        evs[0].add(k, v)
    return cal


@gateway.tool("calendar", "Изменить календарь. Без uid — новое событие: title, start, end. С uid — accept, delete или новые значения полей.",
              {"account": {"type": "string"}, "uid": {"type": "string"}, "accept": {"type": "boolean"}, "delete": {"type": "boolean"},
               "title": {"type": "string"}, "start": {"type": "string", "description": "ISO со смещением: 2026-12-28T12:00:00+03:00"},
               "end": {"type": "string"}, "location": {"type": "string", "description": "ссылка на звонок"}})
async def edit_calendar(ctx: dict, args: dict) -> dict:
    account, uid = str(args["account"]), str(args.get("uid") or "")
    require(ctx, "calendar", "write", account)
    if args.get("delete"):
        if not uid:  # пустой uid — адрес всего календаря
            raise ValueError("delete: нужен uid")
        await asyncio.to_thread(_dav, account, uid, "DELETE")
        return {"deleted": uid}
    if uid:
        cal = icalendar.Calendar.from_ical(await asyncio.to_thread(_dav, account, uid))
    else:
        if not all(args.get(k) for k in ("title", "start", "end")):
            raise ValueError("новое событие: нужны title, start, end")
        uid, cal, e = str(uuid.uuid4()), icalendar.Calendar(), icalendar.Event()
        cal.add("VERSION", "2.0")
        cal.add("PRODID", "-//BelkaBox//RU")
        e.add("UID", uid)
        e.add("DTSTAMP", datetime.now(UTC))
        cal.add_component(e)
    await asyncio.to_thread(_dav, account, uid, "PUT", change(cal, mail.BOXES[account]["user"], args))
    return {"saved": uid}
