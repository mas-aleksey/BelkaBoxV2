"""Почта агентов через Gateway: IMAP/SMTP прямо из коробки, пароли — только здесь.

Ящики — `MAIL_<ИМЯ>_USER/_PASS` в .env, хосты `imap.<домен>:993` и `smtp.<домен>:587`,
другие — `MAIL_<ИМЯ>_IMAP/_SMTP`. Новое ищется по UID, а не по UNSEEN: флаг прочитанности
общий с клиентом человека, поэтому и тело берётся `BODY.PEEK`. Курсор (`uidvalidity`,
`next_uid`) хранит агент у себя в `/state`.
"""

import asyncio
import base64
import contextlib
import html
import imaplib
import logging
import os
import re
import smtplib
import ssl
import threading
from collections import defaultdict
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses

import actions
import gateway
from gateway import Denied, require

log = logging.getLogger("mail")
TLS = ssl.create_default_context()  # без него сертификат сервера не проверяется
TIMEOUT = 15  # подвисший сервер не должен держать прогон
LIMIT = 20


def boxes(env=os.environ) -> dict:
    out = {}
    for k, v in env.items():
        if k.startswith("MAIL_") and k.count("_") == 2 and v:
            _, name, key = k.split("_")
            out.setdefault(name.lower(), {})[key.lower()] = v.strip()
    for a in out.values():
        dom = a["user"].split("@")[1]
        a.setdefault("imap", f"imap.{dom}")
        a.setdefault("smtp", f"smtp.{dom}")
        a["pass"] = "".join(a["pass"].split())  # пароль Google копируется с пробелами
    return out


BOXES = boxes()


def utf7(name: str) -> str:
    """Имя папки → modified UTF-7 (RFC 3501): «Входящие/Счета» → &BBIERQ...-/&BCEERwQ1BEIEMA-."""
    def enc(m):
        return "&" + base64.b64encode(m[0].encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-"
    return re.sub(r"[^\x20-\x7e]+", enc, name.replace("&", "&-"))


def unutf7(name: str) -> str:
    def dec(m):
        b = m[1].replace(",", "/")
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be") if b else "&"
    return re.sub(r"&([^-]*)-", dec, name)


def quoted(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def connect(account: str) -> imaplib.IMAP4_SSL:
    a = BOXES[account]
    m = imaplib.IMAP4_SSL(a["imap"], ssl_context=TLS, timeout=TIMEOUT)
    m.login(a["user"], a["pass"])
    return m


CONNS: dict[str, imaplib.IMAP4_SSL] = {}
LOCKS: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


def imap(account: str, fn, retry: bool = True):
    """fn(m) в общем залогиненном соединении ящика: опрос, preflight и агенты — по очереди в одном.
    Обрыв (сервер закрыл простаивающее, таймаут) — новое соединение и один повтор; retry=False —
    для записи, чтобы не задвоить. ponytail: один ящик — одна очередь, пул — если станет тесно."""
    with LOCKS[account]:
        for attempt in (0, 1):
            m = CONNS.get(account)
            try:
                if m is None:
                    m = CONNS[account] = connect(account)
                return fn(m)
            except (imaplib.IMAP4.abort, OSError):
                CONNS.pop(account, None)
                with contextlib.suppress(Exception):
                    m and m.shutdown()  # сокет без LOGOUT: сервер может быть недоступен
                if attempt or not retry:
                    raise


def folders(m) -> list[dict]:
    """LIST: имя по-человечески и флаги (\\Sent, \\Junk у gmail, \\Spam у mail.ru, \\All…)."""
    out = []
    for x in m.list()[1]:
        # ponytail: экранированные кавычки в имени папки не разбираются
        f = re.match(rb'\((.*?)\) (?:"[^"]*"|NIL) "?(.*?)"?$', x)
        out.append({"name": unutf7(f[2].decode()), "flags": f[1].decode().split()})
    return out


SPAM = {"\\Junk", "\\Spam"}
CLOSED = {"\\Trash", "\\Drafts"}  # корзина и черновики закрыты всем агентам при любых read_folders


def watched(fs: list[dict]) -> list[str]:
    """Папки для разбора. В gmail метки — тоже папки, одно письмо лежит в нескольких;
    «Вся почта» (\\All) даёт каждое один раз, кроме спама — он отдельно. Иначе — все папки,
    кроме корзины, черновиков и неоткрываемых."""
    if any("\\All" in f["flags"] for f in fs):
        return [f["name"] for f in fs if ({"\\All"} | SPAM) & set(f["flags"])]
    return [f["name"] for f in fs if not (CLOSED | {"\\Noselect", "\\NonExistent"}) & set(f["flags"])]


def select(m, folder: str) -> int:
    """Папка только на чтение; возвращает UIDVALIDITY."""
    if any(f["name"] == folder and CLOSED & set(f["flags"]) for f in folders(m)):
        raise Denied(f"PermissionDenied: папка {folder!r} — корзина или черновики, закрыта всем")
    typ, data = m.select(quoted(utf7(folder)), readonly=True)
    if typ != "OK":
        raise ValueError(f"нет папки {folder!r}")
    return int(m.untagged_responses["UIDVALIDITY"][0])


def new_uids(m, since: int) -> list[int]:
    """UID > since. Диапазон `since+1:*` при пустой папке сервер отдаёт последним письмом
    (* — наибольший UID), поэтому фильтр повторяется здесь."""
    _, data = m.uid("SEARCH", f"UID {since + 1}:*")
    return sorted(u for u in map(int, (data[0] or b"").split()) if u > since)


def uidnext(m, folder: str) -> int:
    """STATUS без SELECT: для открытой папки RFC 3501 точности не обещает."""
    _, data = m.status(quoted(utf7(folder)), "(UIDNEXT)")
    return int(re.search(rb"UIDNEXT (\d+)", data[0])[1])


def poll(m) -> dict:
    if m.state == "SELECTED":  # папку оставил прогон; CLOSE после EXAMINE ничего не удаляет
        m.close()
    return {f: uidnext(m, f) for f in watched(folders(m))}


async def watch(account: str, wake, every: int = 30) -> None:
    """Пробуждение по новому письму: раз в `every` с LIST и UIDNEXT папок watched() в общем
    соединении ящика (imap). Обрыв — новое соединение там же; письма, пришедшие за обрыв,
    видны по росту UIDNEXT после него. Новая папка будит со второго опроса: первый только
    запоминает её UIDNEXT. Опрос раз в 30 с заодно держит соединение живым для прогонов."""
    last = {}
    while True:
        try:
            now = await asyncio.to_thread(imap, account, poll)
            grew = any(f in last and n > last[f] for f, n in now.items())
            last = now
            if grew:
                await wake()
        except Exception as e:
            log.warning("%s: опрос почты — %s", account, e)
        await asyncio.sleep(every)


def _list(account: str, folder: str, uidvalidity: int | None, since_uid: int) -> dict:
    return imap(account, lambda m: _list_in(m, folder, uidvalidity, since_uid))


def _list_in(m, folder: str, uidvalidity: int | None, since_uid: int) -> dict:
    uv = select(m, folder)
    if uv != uidvalidity:
        # Первый запуск или папку пересоздали: старые UID ничего не значат. Курсор — в конец
        # папки, писем нет: перечитать всю папку хуже, чем пропустить пересоздание.
        _, data = m.uid("SEARCH", "ALL")
        top = max(map(int, (data[0] or b"").split()), default=0)
        return {"uidvalidity": uv, "next_uid": top, "reset": True, "messages": []}
    uids = new_uids(m, since_uid)[:LIMIT]
    msgs = []
    if uids:
        _, data = m.uid("FETCH", ",".join(map(str, uids)),
                        "(UID BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE MESSAGE-ID)])")
        for part in data:
            if isinstance(part, tuple):
                uid = int(re.search(rb"UID (\d+)", part[0])[1])
                h = message_from_bytes(part[1], policy=policy.default)
                msgs.append({"uid": uid, **{k: str(h[k] or "") for k in ("from", "to", "subject", "date", "message-id")}})
    return {"uidvalidity": uv, "next_uid": max(uids, default=since_uid), "reset": False,
            "messages": sorted(msgs, key=lambda x: x["uid"])}


def text(msg) -> str:
    body = msg.get_body(("plain", "html"))
    if not body:
        return ""
    t = body.get_content()
    if body.get_content_type() == "text/html":
        # ponytail: теги срезаются регуляркой; таблицы и ссылки теряются — html2text, если станет мешать
        t = re.sub(r"(?is)<(script|style).*?</\1>|<[^>]+>", " ", t)
        t = re.sub(r"[ \t\xa0]+", " ", re.sub(r"\n\s*\n+", "\n\n", html.unescape(t)))
    return t.strip()


def _read(account: str, folder: str, uidvalidity: int, uid: int) -> dict:
    return imap(account, lambda m: _read_in(m, folder, uidvalidity, uid))


def _read_in(m, folder: str, uidvalidity: int, uid: int) -> dict:
    if select(m, folder) != uidvalidity:
        raise ValueError("UIDVALIDITY сменилась — перечитай список писем")
    _, data = m.uid("FETCH", str(uid), "(BODY.PEEK[])")
    raw = next((p[1] for p in data if isinstance(p, tuple)), None)
    if raw is None:
        raise ValueError(f"нет письма uid {uid}")
    msg = message_from_bytes(raw, policy=policy.default)
    return {"uid": uid, **{k: str(msg[k] or "") for k in ("from", "to", "cc", "subject", "date", "message-id",
                                                     "list-unsubscribe", "list-unsubscribe-post")},
            "text": text(msg)[:20000],
            "attachments": [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]}


def mailbox(ctx: dict, args: dict) -> tuple[str, str]:
    account, folder = str(args.get("account", "")), str(args.get("folder") or "INBOX")
    require(ctx, "mail", "accounts", account)
    require(ctx, "mail", "read_folders", folder)
    if account not in BOXES:
        raise ValueError(f"ящика {account!r} нет в .env коробки")
    return account, folder


FOLDER = {"account": {"type": "string"}, "folder": {"type": "string", "default": "INBOX"},
          "uidvalidity": {"type": "integer"}}


def _folders(account: str) -> dict:
    fs = imap(account, folders)
    return {"user": BOXES[account]["user"], "folders": fs, "read": watched(fs)}


@gateway.tool("mail", "Папки ящика с флагами IMAP, адрес ящика и read — папки для разбора новых писем.",
              {"account": {"type": "string"}})
async def list_folders(ctx: dict, args: dict) -> dict:
    account = str(args.get("account", ""))
    require(ctx, "mail", "accounts", account)
    if account not in BOXES:
        raise ValueError(f"ящика {account!r} нет в .env коробки")
    return await asyncio.to_thread(_folders, account)


@gateway.tool("mail", "Новые письма папки после курсора: заголовки, до 20 за раз. Без курсора или при "
              "смене uidvalidity — reset и курсор на конец папки. Сохрани uidvalidity и next_uid в /state.",
              {**FOLDER, "since_uid": {"type": "integer", "default": 0}})
async def list_messages(ctx: dict, args: dict) -> dict:
    account, folder = mailbox(ctx, args)
    return await asyncio.to_thread(_list, account, folder, args.get("uidvalidity"), int(args.get("since_uid") or 0))


@gateway.tool("mail", "Письмо целиком: заголовки, текст, имена вложений. Прочитанным не помечается.",
              {**FOLDER, "uid": {"type": "integer"}})
async def read_message(ctx: dict, args: dict) -> dict:
    account, folder = mailbox(ctx, args)
    return await asyncio.to_thread(_read, account, folder, int(args["uidvalidity"]), int(args["uid"]))


@gateway.tool("mail", "Предложить письмо. Уйдёт только после «Одобрить» человека в теме.",
              {"account": {"type": "string"}, "to": {"type": "string"}, "cc": {"type": "string"},
               "subject": {"type": "string"}, "body": {"type": "string"},
               "in_reply_to": {"type": "string", "description": "Message-ID письма, на которое ответ"}})
async def propose_send(ctx: dict, args: dict) -> dict:
    account = str(args.get("account", ""))
    require(ctx, "mail", "accounts", account)
    rcpt = [a for _, a in getaddresses([str(args.get("to", "")), str(args.get("cc", ""))]) if a]
    if not rcpt:
        raise ValueError("нет получателей")
    for a in rcpt:
        require(ctx, "mail", "send_to", a.lower())
    p = {k: str(args.get(k) or "") for k in ("account", "to", "cc", "subject", "body", "in_reply_to")}
    return await actions.propose(ctx, "send_mail", p, f"письмо с {account} → {p['to']}: {p['subject']}")


def _send(p: dict) -> None:
    a = BOXES[p["account"]]
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = a["user"], p["to"], p["subject"]
    if p["cc"]:
        msg["Cc"] = p["cc"]
    if p["in_reply_to"]:
        msg["In-Reply-To"] = msg["References"] = p["in_reply_to"]
    msg.set_content(p["body"])
    with smtplib.SMTP(a["smtp"], 587, timeout=TIMEOUT) as s:
        s.starttls(context=TLS)
        s.login(a["user"], a["pass"])
        s.send_message(msg)
    if "gmail" in a["smtp"]:  # gmail кладёт копию в «Отправленные» сам
        return
    # ponytail: копия в папку с флагом \Sent; без него — только лог
    try:  # письмо уже ушло: сбой копии не должен выглядеть как неотправка и звать повтор
        def copy(m):
            _, data = m.list()
            sent = next((re.search(rb'"[^"]*" "?(.+?)"?$', x)[1].decode() for x in data if b"\\Sent" in x), None)
            if sent:
                m.append(quoted(sent), "(\\Seen)", None, msg.as_bytes())
            else:
                log.warning("%s: нет папки \\Sent, копия не сохранена", p["account"])
        imap(p["account"], copy, retry=False)  # повтор APPEND задвоил бы копию
    except Exception as e:
        log.warning("%s: письмо отправлено, копия в «Отправленные» не сохранена: %s", p["account"], e)


async def _send_exec(row: dict) -> None:
    await asyncio.to_thread(_send, row["payload"])

actions.EXECUTORS["send_mail"] = _send_exec
