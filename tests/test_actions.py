"""Действия с одобрением: агент предлагает сообщение в чат, человек решает кнопкой или словами. Группы нет, всё в личке."""

import asyncio
import os

import box
from aiohttp import web
from box import CALLS, OWNER, press, said, tell, until

os.environ["TG_CHAT_ID"] = "0"
import actions  # noqa: E402
import gateway  # noqa: E402

ASKED, SENT, CHAT, PROPOSE = [], [], [{"id": 1, "chat": "Иван", "out": False}], []
box.write("home/workspace.yaml", "admin: true\nmain: {permissions: {telegram: {}}}\n")
box.write("home/keys.env", "TELEGRAM_DAY_KEY=tk\nTELEGRAM_HOME_KEY=tk\n")
box.agent("home", "day", "permissions: {telegram: {}}")


async def model(r):
    ASKED.append(r["text"])
    while PROPOSE:
        err, text = await box.tool(r["env"]["MCP_TOKEN"], "propose_telegram", chat=5, reply_to=1, why="Иван спросил", text=PROPOSE.pop(0))
        assert not err, text
    return "готово"


async def send(r):
    await asyncio.sleep(0.3)  # окно гонки: второй клик приходит, пока первый исполняется
    SENT.append((await r.json())["text"])
    return web.json_response({})


def edits(card):
    return [c["text"].rpartition("— ")[2] for c in CALLS if c["method"] == "editMessageText" and c["id"] == card["id"]]


async def status(card):
    return (await actions.q("SELECT status FROM pending_actions WHERE message_id = %s", card["id"]))[0]["status"]


async def cards(*texts, to=None):
    """Агент предложил тексты — его карточки в личке. to — сообщение, на которое ответил человек, иначе новый разговор."""
    PROPOSE[:], was = texts, len(said())
    if to:
        tell("ещё", reply=to["id"])
    else:
        await box.api("POST", "/api/send", json={"agent": "day", "text": "займись"})
    new = lambda: [c for c in said()[was:] if "reply_markup" in c]
    await until(lambda: len(new()) == len(texts))
    await settled()
    return new()


async def settled():
    await until(lambda: running(False))


async def running(want):
    return want == bool(await actions.q("SELECT 1 FROM threads WHERE status = 'running'"))


async def test():
    box.model = model
    box.routes += [web.get("/telegram/messages/5", lambda r: box.reply([m for m in CHAT if m["id"] > int(r.query.get("min_id", 0))])),
                   web.post("/telegram/send/5", send)]
    # Рестарт посреди исполнения: повтора нет, человек узнаёт об этом.
    await actions.init()
    await actions.q("INSERT INTO pending_actions (agent, tool, payload, summary, status, thread_id, message_id) "
                    "VALUES ('day', 'send_telegram', '{\"chat\": 5, \"text\": \"до рестарта\"}', 's', 'executing', %s, 1)", OWNER)
    await box.start()
    assert "Действие #1 прервано рестартом" in (await until(lambda: said()))[0]["text"]
    assert await status({"id": 1}) == "failed_unknown" and not SENT

    # Двойное «Одобрить» — одна отправка; решённое не переигрывается, чужому кнопки не работают.
    a, b = await cards("раз", "два")
    assert a["text"].endswith("Иван спросил\n\nраз") and "в Telegram → Иван" in a["text"], a
    press(b, "approve", uid=7)
    press(a, "approve"), press(a, "approve")
    await until(lambda: edits(a))
    press(a, "reject")
    await until(lambda: len([c for c in CALLS if c.get("text") == "Уже решено"]) == 2)
    assert SENT == ["раз"] and edits(a) == ["выполнено"] and await status(a) == "executed" and await status(b) == "pending"

    # «Поправить» → ответ на карточку: старое отменено, агент узнаёт о правке и о решениях, предлагает новое.
    press(b, "edit")
    await until(lambda: edits(b))
    c, = await cards("два, короче", to=b)
    ask = ASKED[-1]
    assert "просит поправить действие #3" in ask and "ещё" in ask and "#2 — выполнено" in ask, ask
    assert await status(b) == "superseded" and await status(c) == "pending" and SENT == ["раз"]

    # Словами: «да» реплаем — одобрение этой карточки, другой текст — правка.
    tell("Да.", reply=c["id"])
    await until(lambda: edits(c))
    assert SENT.pop() == "два, короче" and edits(c) == ["выполнено"]
    d, e = await cards("три", "четыре", to=c)
    n = len(ASKED)
    tell("да", reply=d["id"])
    await until(lambda: edits(d))
    assert SENT.pop() == "три" and await status(e) == "pending" and len(ASKED) == n
    tell("мягче", reply=e["id"])
    await until(lambda: len(ASKED) > n)
    assert "мягче" in ASKED[-1] and await status(e) == "superseded" and not SENT[1:]
    await settled()

    # Без реплая — главному, о карточке последним сообщением: одна — одобрена, две — вопрос, которая; ниже ответ — «да» ему.
    async def main_cards(*texts):
        PROPOSE[:], was = texts, len(said())
        tell("предложи")
        await until(lambda: len([c for c in said()[was:] if "reply_markup" in c]) == len(texts))
        await settled()
        return said()[-len(texts):]
    h, = await main_cards("семь")
    tell("да")
    await until(lambda: edits(h))
    assert SENT.pop() == "семь" and edits(h) == ["выполнено"]
    i, j = await main_cards("восемь", "девять")
    tell("да")
    await until(lambda: said()[-1]["text"].startswith("Ждут #"))
    n = len(ASKED)
    tell("погоди", reply=said()[-1]["id"])
    await until(lambda: len(ASKED) > n)
    await until(lambda: said()[-1]["text"] == "готово")
    tell("да")
    await until(lambda: len(ASKED) == n + 2)
    assert ASKED[-1] == "да" and [await status(x) for x in (i, j)] == ["pending"] * 2 and not SENT[1:]
    await settled()

    # Человек ответил в чате сам: то, что отправила коробка, — не его ответ; ждущая карточка закрывается, одобренная не уходит.
    f, g = await cards("пять", "шесть")
    CHAT.append({"id": 2, "chat": "Иван", "out": True, "text": "раз"})
    await actions.sweep()
    assert await status(f) == "pending"
    CHAT.append({"id": 3, "chat": "Иван", "out": True, "text": "я сам"})
    press(f, "approve")
    await until(lambda: edits(f))
    assert edits(f) == ["не отправлено: уже ответил сам"] and "пять" not in SENT
    await actions.sweep()
    assert edits(g) == ["уже ответил сам"] and await status(g) == "answered"

    # Слишком длинное для карточки агенту возвращается ошибкой: человек одобряет то, что видит.
    token = gateway.issue("day", {"telegram": {}})
    err, text = await box.tool(token, "propose_telegram", chat=5, text="x" * 3500)
    assert err and "не помещается" in text

    # Соединение с базой оборвалось (рестарт Postgres) — новое, запрос не теряется.
    pid = (await actions.q("SELECT pg_backend_pid() AS p"))[0]["p"]
    with box.psycopg.connect(box.PG, autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(%s)", [pid])
    assert (await actions.q("SELECT pg_backend_pid() AS p"))[0]["p"] != pid

box.run(test)
