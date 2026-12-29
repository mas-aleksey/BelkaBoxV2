"""Почтовый адаптер без сети: python3 tests/test_mail.py.

Фейковый IMAP отвечает как сервер; проверяются курсор UID/UIDVALIDITY, кодировки и права.
"""

import asyncio
import os
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
os.environ.update(MAIL_GMAIL_USER="me@gmail.com", MAIL_GMAIL_PASS="ab cd", MAIL_ACME_USER="me@acme.dev",
                  MAIL_ACME_PASS="x", MAIL_ACME_IMAP="mail.acme.dev")
proposed = []


async def fake_propose(ctx, tool, payload, summary):
    proposed.append((tool, payload))
    return {"action_id": 1}

sys.modules["actions"] = types.SimpleNamespace(EXECUTORS={}, propose=fake_propose)
from adapters import mail  # noqa: E402
import gateway  # noqa: E402

KOI = "=?koi8-r?B?" + __import__("base64").b64encode("Счёт за декабрь".encode("koi8-r")).decode() + "?="
MSG = (f"From: =?windows-1251?Q?=C8=E2=E0=ED?= <a@x.ru>\r\nSubject: {KOI}\r\n"
       "Content-Type: text/html; charset=utf-8\r\n\r\n<p>Привет&nbsp;<b>мир</b></p>").encode()


GMAIL = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasChildren \\Noselect) "/" "[Gmail]"',
         b'(\\All \\HasNoChildren) "/" "[Gmail]/&BBIEQQRP- &BD8EPgRHBEIEMA-"',
         b'(\\HasNoChildren \\Trash) "/" "[Gmail]/&BBoEPgRABDcEOAQ9BDA-"',
         b'(\\HasNoChildren \\Junk) "/" "[Gmail]/&BCEEPwQwBDw-"', b'(\\HasNoChildren) "/" "paperless"']
MAILRU = [b'(\\Inbox) "/" "INBOX"', b'() "/" "Paperless"', b'(\\Spam) "/" "&BCEEPwQwBDw-"',
          b'(\\Sent) "/" "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"', b'(\\Drafts) "/" "&BCcENQRABD0EPgQyBDgEOgQ4-"',
          b'(\\Trash) "/" "&BBoEPgRABDcEOAQ9BDA-"']


class FakeImap:
    uidvalidity, uids, selected = 7, [3, 5], None

    def list(self):
        return "OK", GMAIL

    def select(self, name, readonly):
        assert readonly
        FakeImap.selected = name
        self.untagged_responses = {"UIDVALIDITY": [str(self.uidvalidity).encode()]}
        return "OK", [b""]

    def uid(self, cmd, *a):
        if cmd == "SEARCH":
            if a[0] == "ALL":
                return "OK", [" ".join(map(str, self.uids)).encode()]
            lo = int(a[0].split()[1].split(":")[0])
            # как сервер: «lo:*» при lo > max отдаёт последнее письмо
            got = [u for u in self.uids if u >= lo] or self.uids[-1:]
            return "OK", [" ".join(map(str, got)).encode()]
        if a[1] == "(BODY.PEEK[])":
            return "OK", [(b"1 (UID 5 BODY[] {1}", MSG), b")"]
        assert "BODY.PEEK[HEADER.FIELDS" in a[1]
        return "OK", [(f"1 (UID {u} BODY[HEADER] {{1}}".encode(), MSG.split(b"\r\n\r\n")[0]) for u in a[0].split(",")]

    def logout(self):
        pass


opened = []
mail.connect = lambda account: opened.append(account) or FakeImap()
ctx = {"agent": "a", "perms": {"mail": {"accounts": ["gmail"], "read_folders": ["INBOX", "Входящие/*"],
                                        "send_to": ["*@mycompany.com"]}}}


def call(name, **args):
    return asyncio.run(gateway.call(ctx, "tools/call", {"name": name, "arguments": args}))


def out(r):
    import json
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


# Пароль Google с пробелами склеен, хосты из домена или из .env.
assert mail.BOXES["gmail"] == {"user": "me@gmail.com", "pass": "abcd", "imap": "imap.gmail.com", "smtp": "smtp.gmail.com"}
assert mail.BOXES["acme"]["imap"] == "mail.acme.dev"
# Папки — modified UTF-7.
assert mail.utf7("Отправленные") == "&BB4EQgQ,BEAEMAQyBDsENQQ9BD0ESwQ1-"
assert mail.utf7("A&B/Счета") == "A&-B/&BCEERwQ1BEIEMA-"

# Папки: имена из UTF-7, у gmail — «Вся почта» и спам, у mail.ru — всё без корзины и черновиков.
assert mail.unutf7(mail.utf7("A&B/Счета")) == "A&B/Счета"


class L:
    def __init__(self, rows):
        self.rows = rows

    def list(self):
        return "OK", self.rows


assert mail.watched(mail.folders(L(GMAIL))) == ["[Gmail]/Вся почта", "[Gmail]/Спам"]
assert mail.watched(mail.folders(L(MAILRU))) == ["INBOX", "Paperless", "Спам", "Отправленные"]

# Первый запуск — курсор в конец, писем нет.
r = out(call("list_messages", account="gmail"))
assert r == {"uidvalidity": 7, "next_uid": 5, "reset": True, "messages": []}, r
# Новых нет: сервер отдал последнее письмо на «6:*», фильтр его отбросил.
r = out(call("list_messages", account="gmail", uidvalidity=7, since_uid=5))
assert r["messages"] == [] and r["next_uid"] == 5 and not r["reset"], r
# Пришло письмо 9 — только оно, заголовки раскодированы (KOI8-R, windows-1251).
FakeImap.uids = [3, 5, 9]
r = out(call("list_messages", account="gmail", uidvalidity=7, since_uid=5))
assert [m["uid"] for m in r["messages"]] == [9] and r["next_uid"] == 9, r
assert r["messages"][0]["subject"] == "Счёт за декабрь" and r["messages"][0]["from"] == "Иван <a@x.ru>", r
# Папку пересоздали — reset, старый курсор не применяется.
FakeImap.uidvalidity = 8
assert out(call("list_messages", account="gmail", uidvalidity=7, since_uid=5))["reset"]
# Кириллическая папка по шаблону прав уходит на сервер в UTF-7.
out(call("list_messages", account="gmail", folder="Входящие/Счета", uidvalidity=8, since_uid=0))
assert FakeImap.selected == '"' + mail.utf7("Входящие/Счета") + '"'
# Письмо целиком: html → текст, с другой UIDVALIDITY — ошибка, а не чужое письмо.
r = out(call("read_message", account="gmail", uidvalidity=8, uid=5))
assert r["text"] == "Привет мир" and r["subject"] == "Счёт за декабрь", r
assert call("read_message", account="gmail", uidvalidity=7, uid=5)["isError"]
# Корзина закрыта и при read_folders "*".
ctx["perms"]["mail"]["read_folders"].append("*")
r = call("read_message", account="gmail", folder="[Gmail]/Корзина", uidvalidity=8, uid=5)
assert r["isError"] and "PermissionDenied" in r["content"][0]["text"], r
ctx["perms"]["mail"]["read_folders"].pop()
assert opened == ["gmail"], opened  # все вызовы — в одном соединении ящика

# Права: чужой ящик, папка вне read_folders, адрес вне send_to — отказ с аудитом.
for name, args in [("list_messages", {"account": "acme"}),
                   ("list_messages", {"account": "gmail", "folder": "Spam"}),
                   ("propose_send", {"account": "gmail", "to": "boss@mycompany.com, x@evil.com", "subject": "s", "body": "b"})]:
    r = call(name, **args)
    assert r["isError"] and "PermissionDenied" in r["content"][0]["text"], r
assert not proposed
out(call("propose_send", account="gmail", to="Boss <Boss@MyCompany.com>", subject="s", body="b"))
assert proposed[0][0] == "send_mail" and proposed[0][1]["to"] == "Boss <Boss@MyCompany.com>"
print("ok")

# Опрос UIDNEXT по папкам: будит только на рост, после обрыва — новое соединение и рост за обрыв.
seq, conns, woke = [10, 10, OSError("timeout"), 12, 12], [], []


class Stop(BaseException):  # не Exception: watch его не ловит
    pass


class StatusImap:
    state = "SELECTED"  # папку оставил прогон: опрос её закрывает
    closed = 0

    def close(self):
        StatusImap.closed += 1
        self.state = "AUTH"

    def list(self):
        return "OK", MAILRU[:2]

    def status(self, box, what):
        assert what == "(UIDNEXT)"
        if box == '"Paperless"':
            return "OK", [b'"Paperless" (UIDNEXT 1)']
        assert box == '"INBOX"', box
        if not seq:
            raise Stop
        v = seq.pop(0)
        if isinstance(v, Exception):
            raise v
        return "OK", [f"INBOX (UIDNEXT {v})".encode()]

    def shutdown(self):
        pass


def fake_connect(account):
    conns.append(account)
    return StatusImap()


async def wake():
    woke.append(1)


mail.connect = fake_connect
mail.CONNS.clear()  # соединение FakeImap из тестов выше
try:
    asyncio.run(mail.watch("gmail", wake, every=0))
except Stop:
    pass
assert conns == ["gmail", "gmail"] and len(woke) == 1 and StatusImap.closed == 2, (conns, woke, StatusImap.closed)
print("ok watch")
