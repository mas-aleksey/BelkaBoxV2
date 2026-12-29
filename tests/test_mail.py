"""Почта на всей коробке: письма с сервера IMAP, права, пробуждение агента, отправка по SMTP после «Одобрить»."""

import asyncio
import base64
import json
import re

import box
from box import CALLS, agent, api, idle, said, tool, until

import actions
import flows
import gateway
from adapters import mail

with open("/etc/hosts", "a") as f:
    f.write("127.0.0.1 imap.forged.dev smtp.forged.dev\n")  # этих имён в сертификате нет: сервер подменили
flows.rescan.__defaults__ = (0.2,)  # и настройки на диске — чаще, чем раз в минуту
mail.watch.__defaults__ = (0.2,)  # опрос ящика — чаще, чем раз в 30 с
PERMS = {"mail": {"accounts": ["gmail", "acme", "forged"], "read_folders": ["INBOX", "Входящие/*"], "send_to": ["*@mycompany.com"]}}
agent("w", "a", "trigger: {mail: [gmail]}\n")
box.write("w/workspace.yaml", "title: W\n")
KEYS = box.write("w/keys.env", """MAIL_GMAIL_USER=me@gmail.com
MAIL_GMAIL_PASS=ab cd
MAIL_ACME_USER=me@acme.dev
MAIL_ACME_PASS=x
MAIL_ACME_IMAP=mail.acme.dev
MAIL_FORGED_USER=me@forged.dev
MAIL_FORGED_PASS=x
""")
agent("x", "alien")
box.write("x/workspace.yaml", "title: X\n")

KOI = "=?koi8-r?B?" + base64.b64encode("Счёт за декабрь".encode("koi8-r")).decode() + "?="
MSG = (f"From: =?windows-1251?Q?=C8=E2=E0=ED?= <a@x.ru>\r\nSubject: {KOI}\r\n"
       "Content-Type: text/html; charset=utf-8\r\n\r\n<p>Привет&nbsp;<b>мир</b></p>").encode()


def folder(flags="", *uids):
    return {"flags": flags, "uidvalidity": 7, "mails": dict.fromkeys(uids, MSG)}


# Имена папок — как их отдают серверы, в modified UTF-7.
SERVER = {"me@gmail.com": ("abcd", {
    "INBOX": folder("\\HasNoChildren", 3, 5), "[Gmail]": folder("\\HasChildren \\Noselect"),
    "[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-": folder("\\All", 3, 5), "[Gmail]/&BBoEPgRABDcEOAQ9BDA-": folder("\\Trash", 1),
    "[Gmail]/&BCEEPwQwBDw-": folder("\\Junk"), "&BBIERQQ+BDQETwRJBDgENQ-/&BCEERwQ1BEIEMA-": folder("", 2), "paperless": folder()}),
    "me@acme.dev": ("x", {"INBOX": folder("\\Inbox"), "Paperless": folder(), "&BCEEPwQwBDw-": folder("\\Spam"),
                          "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-": folder("\\Sent"), "&BCcENQRABD0EPgQyBDgEOgQ4-": folder("\\Drafts"),
                          "&BBoEPgRABDcEOAQ9BDA-": folder("\\Trash")})}
LOGINS, OPEN, SMTP = [], [], []  # входы в ящики, открытые соединения IMAP, отправленное: (вход, кому, письмо)


async def imap(r, w):
    """Сервер IMAP: ровно команды, которыми пользуется почта."""
    OPEN.append(w)
    w.write(b"* OK IMAP4rev1\r\n")
    boxes = opened = None
    while line := (await r.readline()).decode().rstrip("\r\n"):
        tag, cmd, *rest = line.split(" ", 2)
        cmd, rest = cmd.upper(), rest[0] if rest else ""
        say, end = lambda s: w.write(f"* {s}\r\n".encode()), "OK"
        name = rest[1:].partition('"')[0] if rest.startswith('"') else rest.split(" ")[0]
        if cmd == "CAPABILITY":
            say("CAPABILITY IMAP4rev1")
        elif cmd == "LOGIN":
            user, password = (x.strip('"') for x in rest.split(" "))
            assert password == SERVER[user][0], "неверный пароль"
            LOGINS.append(user)
            boxes = SERVER[user][1]
        elif cmd == "LIST":
            for n, f in boxes.items():
                say(f'LIST ({f["flags"]}) "/" "{n}"')
        elif cmd == "EXAMINE":  # только чтение: SELECT снял бы отметку «новое» у человека
            opened = boxes[name]
            say(f"{len(opened['mails'])} EXISTS")
            say(f"OK [UIDVALIDITY {opened['uidvalidity']}]")
        elif cmd == "CLOSE":
            opened = None
        elif cmd == "STATUS":
            assert opened is None, "STATUS при открытой папке"
            say(f'STATUS "{name}" (UIDNEXT {max(boxes[name]["mails"], default=0) + 1})')
        elif cmd == "UID" and rest.startswith("SEARCH"):
            uids = sorted(opened["mails"])
            if m := re.search(r"UID (\d+):\*", rest):  # «lo:*» при lo больше последнего отдаёт последнее письмо
                uids = [u for u in uids if u >= int(m[1])] or uids[-1:]
            say("SEARCH " + " ".join(map(str, uids)))
        elif cmd == "UID":
            _, uids, what = rest.split(" ", 2)
            assert "BODY.PEEK[" in what, "письмо стало бы прочитанным"
            for u in map(int, uids.split(",")):
                if data := opened["mails"].get(u):
                    data = data.split(b"\r\n\r\n")[0] + b"\r\n\r\n" if "HEADER" in what else data
                    w.write(f"* 1 FETCH (UID {u} BODY[] {{{len(data)}}}\r\n".encode() + data + b")\r\n")
        elif cmd == "APPEND":
            w.write(b"+ go\r\n")
            boxes[name]["mails"][99] = await r.readexactly(int(re.search(r"\{(\d+)\}$", rest)[1]))
            await r.readline()
        else:
            end = "BAD"
        w.write(f"{tag} {end} done\r\n".encode())
    w.close()


async def smtp(r, w):
    w.write(b"220 smtp\r\n")
    who, to, secure = None, [], False
    while line := (await r.readline()).decode().rstrip("\r\n"):
        match line.split(" ")[0].upper():
            case "EHLO":
                w.write(b"250-smtp\r\n250 AUTH PLAIN\r\n" if secure else b"250-smtp\r\n250 STARTTLS\r\n")
            case "STARTTLS":
                w.write(b"220 go\r\n")
                await w.start_tls(box._tls())
                secure = True
            case "AUTH":
                who = base64.b64decode(line.split(" ")[2]).decode().split("\0")[1:]
                w.write(b"235 ok\r\n")
            case "RCPT":
                to.append(re.search("<(.+)>", line)[1])
                w.write(b"250 ok\r\n")
            case "DATA":
                w.write(b"354 go\r\n")
                SMTP.append((who, to, mail.message_from_bytes((await r.readuntil(b"\r\n.\r\n"))[:-5], policy=mail.policy.default)))
                w.write(b"250 ok\r\n")
            case "QUIT":
                w.write(b"221 bye\r\n")
                break
            case _:
                w.write(b"250 ok\r\n")
    w.close()


async def call(token, name, **args):
    err, text = await tool(token, name, **args)
    assert not err, text
    return json.loads(text)


async def refused(token, name, why="PermissionDenied", **args):
    err, text = await tool(token, name, **args)
    assert err and why in text, text


async def reading(t):
    inbox = SERVER["me@gmail.com"][1]["INBOX"]
    # Первый запуск — курсор в конец, писем нет; нового нет — пусто; пришло — только оно, заголовки раскодированы.
    r = await call(t, "list_messages", account="gmail")
    assert r == {"uidvalidity": 7, "next_uid": 5, "reset": True, "messages": []}, r
    new = lambda **kw: call(t, "list_messages", account="gmail", **{"uidvalidity": 7, "since_uid": 5, **kw})
    r = await new()
    assert r["messages"] == [] and r["next_uid"] == 5 and not r["reset"], r
    inbox["mails"][9] = MSG
    r = await new()
    assert [(m["uid"], m["subject"], m["from"]) for m in r["messages"]] == [(9, "Счёт за декабрь", "Иван <a@x.ru>")] and r["next_uid"] == 9, r
    # Папку пересоздали: старый курсор не применяется, письмо по старому номеру не отдаётся.
    inbox["uidvalidity"] = 8
    assert (await new())["reset"]
    await refused(t, "read_message", "UIDVALIDITY", account="gmail", uidvalidity=7, uid=5)
    r = await call(t, "read_message", account="gmail", uidvalidity=8, uid=5)
    assert (r["text"], r["subject"]) == ("Привет мир", "Счёт за декабрь"), r
    # Русские имена папок; для разбора у gmail — «Вся почта» и спам, у остальных — всё без корзины и черновиков.
    assert len((await new(folder="Входящие/Счета", since_uid=0))["messages"]) == 1
    wide = gateway.issue("a", {"mail": {"accounts": ["*"], "read_folders": ["*"]}})
    assert (await call(t, "list_folders", account="gmail"))["read"] == ["[Gmail]/Вся почта", "[Gmail]/Спам"]
    assert (await call(t, "list_folders", account="acme"))["read"] == ["INBOX", "Paperless", "Спам", "Отправленные"]
    # Чужой ящик и папка вне прав — отказ; корзина закрыта и при «*».
    await refused(gateway.issue("a", {"mail": {"accounts": ["gmail"], "read_folders": ["*"]}}), "list_messages", account="acme")
    await refused(t, "list_messages", account="gmail", folder="paperless")
    await refused(wide, "read_message", account="gmail", folder="[Gmail]/Корзина", uidvalidity=7, uid=1)
    # Ящик — своего воркспейса: чужого нет, даже если права его называют.
    await refused(gateway.issue("alien", PERMS), "list_messages", "нет в keys.env", account="gmail")
    # Сервер с чужим сертификатом пароля не получает.
    await refused(t, "list_messages", "CERTIFICATE_VERIFY_FAILED", account="forged")
    assert "me@forged.dev" not in str(LOGINS), LOGINS


async def waking():
    async def runs(n):
        return len(await actions.q("SELECT id FROM runs WHERE name = 'agent-a'")) == n
    letter = lambda uid: SERVER["me@gmail.com"][1]["[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-"]["mails"].update({uid: MSG})
    await until(lambda: runs(1))  # старт коробки: письма могли прийти, пока она лежала
    await idle()
    await asyncio.sleep(0.6)
    assert await runs(1)  # нового нет — агента не будят
    letter(10)
    await until(lambda: runs(2))
    await idle()
    # Обрыв связи: опрос входит заново, письмо за время обрыва не потеряно.
    logins = len(LOGINS)
    letter(11)
    for w in OPEN:
        w.transport.abort()
    await until(lambda: runs(3))
    await idle()
    assert len(LOGINS) > logins
    # Пауза: письмо не будит; «Включить» — сразу прогон.
    await api("POST", "/api/schedules/agent-a", json={"action": "pause"})
    letter(12)
    await asyncio.sleep(0.8)
    assert await runs(3)
    await api("POST", "/api/schedules/agent-a", json={"action": "resume"})
    await until(lambda: runs(4))
    await idle()
    # Два нажатия «Запустить сейчас» — один прогон.
    await asyncio.gather(*[api("POST", "/api/schedules/agent-a", json={"action": "run"}) for _ in range(2)])
    await until(lambda: runs(5))
    await idle()
    assert await runs(5)


async def keys():
    """Ящик подключили, сменили пароль и отключили правкой keys.env: коробка подхватывает на ходу."""
    runs = lambda: actions.q("SELECT id FROM runs WHERE name = 'agent-late'")

    async def count(n):
        return len(await runs()) == n
    agent("l", "late", "trigger: {mail: [post]}\n")
    box.write("l/workspace.yaml", "title: L\n")
    await asyncio.sleep(0.6)
    assert not await runs()
    f = box.write("l/keys.env", "MAIL_POST_USER=me@acme.dev\nMAIL_POST_PASS=wrong\nMAIL_POST_IMAP=mail.acme.dev\n")
    await until(runs)
    f.write_text(f.read_text().replace("wrong", "x"))
    await until(lambda: "me@acme.dev" in LOGINS)
    await idle()
    was, inbox = len(await runs()), SERVER["me@acme.dev"][1]["INBOX"]["mails"]
    inbox[50] = MSG
    await until(lambda: count(was + 1))
    del inbox[50]
    assert len([n for n, _ in flows.MAIL if n == "late"]) == 1  # опрос с прежним паролем снят
    f.unlink()
    await until(lambda: not [n for n, _ in flows.MAIL if n == "late"])
    assert [n for n, _ in flows.MAIL] == ["a"]
    await idle()


async def sending():
    letter = {"to": "Boss <Boss@MyCompany.com>", "subject": "Отчёт", "body": "тело", "in_reply_to": "<1@x>"}

    async def turn(req):
        t = gateway.issue("a", PERMS)
        await refused(t, "propose_send", account="acme", **{**letter, "to": "boss@mycompany.com, x@evil.com"})
        for long in ({"body": "я" * 3500}, {"subject": "я" * 2000}):  # человек одобряет то, что видит на карточке целиком
            await refused(t, "propose_send", "не помещается", account="acme", **{**letter, **long})
        gateway.RUNS[req["env"]["MCP_TOKEN"]]["perms"] = PERMS
        for account in ("acme", "gmail", "forged"):
            await call(req["env"]["MCP_TOKEN"], "propose_send", account=account, **letter)
        return "готово"
    box.model = turn
    await api("POST", "/api/send", json={"agent": "a", "text": "отправь"})
    cards = lambda: [c for c in said() if "reply_markup" in c]
    await until(lambda: len(cards()) == 3)
    ids = [r["id"] for r in await actions.q("SELECT id FROM pending_actions ORDER BY id")]
    assert not SMTP and len(ids) == 3  # без человека ничего не уходит
    # Правка в панели видна на карточке и уходит в письме.
    await api("POST", f"/api/actions/{ids[0]}", json={"subject": "Отчёт за декабрь"})
    assert "Отчёт за декабрь" in [c for c in CALLS if c["method"] == "editMessageText"][-1]["text"]
    for i in ids:
        await api("POST", f"/api/actions/{i}", json={"verdict": "approve"})
    assert len(SMTP) == 2, SMTP  # третье — серверу с чужим сертификатом: ни письма, ни пароля
    who, to, m = SMTP[0]
    assert (who, to) == (["me@acme.dev", "x"], ["Boss@MyCompany.com"]), SMTP[0]
    assert (m["Subject"], m["In-Reply-To"], m.get_content().strip()) == ("Отчёт за декабрь", "<1@x>", "тело"), m
    assert SMTP[1][0] == ["me@gmail.com", "abcd"]  # пароль Google — без пробелов
    # Копия — в «Отправленные»; gmail кладёт её сам. Решённое не переигрывается.
    sent = SERVER["me@acme.dev"][1]["&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"]["mails"]
    assert b"In-Reply-To: <1@x>" in sent[99] and not any(99 in f["mails"] for f in SERVER["me@gmail.com"][1].values())
    await api("POST", f"/api/actions/{ids[0]}", 409, json={"verdict": "approve"})
    await api("POST", f"/api/actions/{ids[0]}", 409, json={"subject": "x"})
    assert len(SMTP) == 2


async def test():
    await asyncio.start_server(imap, "127.0.0.1", 993, ssl=box._tls())
    await asyncio.start_server(smtp, "127.0.0.1", 587)
    await box.start()
    await waking()
    await keys()
    await reading(gateway.issue("a", PERMS))
    await sending()

box.run(test)
