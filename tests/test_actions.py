"""pending_actions на настоящем Postgres: двойное «Одобрить», «Поправить», рестарт посреди исполнения.

Запуск внутри коробки (нужен её Postgres), во временной базе actions_test:
  docker cp src/actions.py belkaboxv2:/tmp/t/ && docker cp src/threads.py belkaboxv2:/tmp/t/ && docker cp tests/test_actions.py belkaboxv2:/tmp/t/
  docker exec -w /tmp/t belkaboxv2 python3 test_actions.py
"""

import asyncio
import os
import sys
import types

import psycopg

base = os.environ.get("DATABASE_URL")
if not base:  # снаружи коробки Postgres нет: пропуск, а не вечно красный тест
    sys.exit(print("skip: нужен DATABASE_URL, запуск — в шапке файла"))
with psycopg.connect(base, autocommit=True) as c:
    c.execute("DROP DATABASE IF EXISTS actions_test")
    c.execute("CREATE DATABASE actions_test")
os.environ["DATABASE_URL"] = base.rsplit("/", 1)[0] + "/actions_test"
sys.modules["gateway"] = types.SimpleNamespace(tool=lambda *a, **k: (lambda f: f))
import actions  # noqa: E402

done = []


async def slow(row):
    await asyncio.sleep(0.3)  # окно гонки: второй клик приходит, пока первый исполняется
    done.append(row["id"])

actions.EXECUTORS["t"] = slow


async def click(aid, verdict):
    row = await actions.decide(aid, verdict)
    return await actions.execute(row) if row and verdict == "approve" else row


async def main():
    import threads
    await actions.init()
    await threads.init()
    ctx = {"agent": "a"}
    a1 = (await actions.propose(ctx, "t", {"x": 1}, "s"))["action_id"]
    a2 = (await actions.propose(ctx, "t", {"x": 2}, "s"))["action_id"]
    assert ctx["actions"] == [a1, a2]
    await actions.attach(ctx["actions"], 7, "s1")

    # Двойное «Одобрить»: исполнитель один раз, второй клик — None.
    r = await asyncio.gather(click(a1, "approve"), click(a1, "approve"))
    assert sorted(map(str, r)) == ["None", "выполнено"], r
    assert done == [a1], done
    assert await actions.decide(a1, "reject") is None  # решённое не переигрывается

    # «Поправить» → ответ в теме: старое superseded, правка в промпте, новое — новый id.
    assert (await actions.decide(a2, "edit"))["status"] == "editing"
    text = await actions.take_edits("s1", "сделай x=3")
    assert f"#{a2}" in text and text.endswith("сделай x=3"), text
    assert await actions.take_edits("s1", "ещё") == "ещё"  # правка забирается один раз
    a3 = (await actions.propose({"agent": "a"}, "t", {"x": 3}, "s"))["action_id"]
    assert a3 > a2

    # Рестарт посреди исполнения: executing → failed_unknown, без повтора.
    await actions.q("UPDATE pending_actions SET status = 'executing' WHERE id = %s", a3)
    assert [r["id"] for r in await actions.init()] == [a3]
    st = {r["id"]: r["status"] for r in await actions.q("SELECT id, status FROM pending_actions")}
    assert st == {a1: "executed", a2: "superseded", a3: "failed_unknown"}, st
    assert done == [a1]
    await words()
    await own()
    print("ok")


async def words():
    """«Да» словами: карточка реплаем или последним сообщением; другой текст — правка."""
    import threads
    synced = []

    async def sync_card(row, note):
        synced.append((row["id"], note))
    sys.modules["tg"] = types.SimpleNamespace(sync_card=sync_card)
    status = lambda i: actions.q("SELECT status FROM pending_actions WHERE id = %s", i)

    async def cards(*mids):
        ids = [(await actions.propose({"agent": "a"}, "t", {"text": "привет", "why": "Иван спросил"}, "s"))["action_id"] for _ in mids]
        await actions.attach(ids, 7, "s2")
        for i, m in zip(ids, mids):
            await actions.q("UPDATE pending_actions SET message_id = %s WHERE id = %s", m, i)
        await threads.add_msgs(tid, list(mids))
        return ids
    tid = await threads.save(None, "a", 7, "s2", "ok")

    async def say(text, msg=None):
        return await actions.answer(await threads.get(tid), msg, text)

    a, = await cards(101)
    assert await say("Да.") == "выполнено" and (await status(a))[0]["status"] == "executed" and synced == [(a, "выполнено")]
    assert await say("да") is None  # второй раз — обычное сообщение агенту
    b, c = await cards(102, 103)
    assert f"#{b}, #{c}" in await say("да") and (await status(b))[0]["status"] == "pending"
    assert await say("короче") is None and (await status(b))[0]["status"] == "pending"  # непонятно к какой — агенту как есть
    assert await say("да", 102) == "выполнено" and (await status(c))[0]["status"] == "pending"
    assert await say("короче", 103) is None and (await status(c))[0]["status"] == "editing"
    assert f"#{c}" in await actions.take_edits("s2", "короче")
    d, = await cards(104)
    await threads.add_msgs(tid, [105])  # после карточки агент спросил другое: «да» — ему
    assert await say("да") is None and (await status(d))[0]["status"] == "pending"
    assert await say("да", 105) is None and (await status(d))[0]["status"] == "pending"
    # Без реплая в группе — разговор нижнего сообщения, а не свежий прогон без сообщений; в личке — свежий.
    silent = await threads.save(None, "a", 7, "s3", "ok")
    assert (await threads.find(7, None, ["a"]))["id"] == tid and (await threads.latest(7, None, "a"))["id"] == silent
    # В личке пишут и фоновые агенты: им — только реплай, без него — ассистенту.
    bg = await threads.save(None, "bg", 7, "s4", "ok")
    await threads.add_msgs(bg, [106])
    assert (await threads.latest(7, None, "a"))["id"] == silent and (await threads.latest(7, 106, "a"))["id"] == bg
    row = {"id": 1, "agent": "a", "summary": "s", "payload": {"text": "привет", "why": "Иван спросил"}}
    assert actions.card(row).endswith("Иван спросил\n\nпривет")
    try:
        await actions.propose({"agent": "a"}, "t", {"text": "x" * 2001}, "s")
        raise AssertionError("длинный текст прошёл")
    except ValueError:
        pass


async def own():
    """Человек ответил в чате сам: карточки нет, ждущая закрыта, одобренная не ушла; решения видит агент."""
    import threads
    said, sent = [], []

    async def send(row):
        sent.append(row["id"])

    async def sync_card(row, note):
        sent.append(note)
    actions.EXECUTORS["chat"], actions.REPLIES["chat"] = send, lambda agent, p: said[0]() if said and callable(said[0]) else said
    sys.modules["tg"] = types.SimpleNamespace(sync_card=sync_card)
    status = lambda: actions.q("SELECT id, status FROM pending_actions WHERE tool = 'chat' ORDER BY id")
    new = lambda text: actions.propose({"agent": "a"}, "chat", {"text": text}, "s")
    ids = [(await new(t))["action_id"] for t in ("раз", "два", "три")]
    await threads.save(None, "a", 7, "s9", "ok")
    await actions.attach(ids, 7, "s9")
    await actions.sweep()
    assert await click(ids[0], "approve") == "выполнено" and sent == [ids[0]]
    said[:] = ["раз"]  # это отправила коробка: соседние карточки живы
    await actions.sweep()
    assert [r["status"] for r in await status()] == ["executed", "pending", "pending"]
    said[:] = ["раз", "я сам"]
    assert (await click(ids[1], "approve")).startswith("не отправлено") and sent == [ids[0]]
    assert (await new("четыре"))["status"] == "answered"
    await actions.sweep()
    assert [r["status"] for r in await status()] == ["executed", "answered", "answered"] and sent[-1] == "уже ответил сам"
    said[:] = [lambda: 1 / 0]  # чат не прочитался — решает человек
    assert (await new("пять"))["status"] == "pending"
    text = await actions.take_edits("s9", "привет")
    assert text == f"привет{actions.TOLD}#{ids[0]} — выполнено, #{ids[1]} — уже ответил сам, #{ids[2]} — уже ответил сам", text
    tid = (await actions.q("SELECT id FROM threads WHERE session = 's9'"))[0]["id"]
    await threads.save(tid, "a", 7, "s9", "ok")
    assert await actions.take_edits("s9", "ещё") == "ещё"

    # соединение одно на всех, после обрыва (рестарт Postgres) — новое, запрос не теряется
    pid = lambda: actions.q("SELECT pg_backend_pid() AS p")
    pids = {r[0]["p"] for r in await asyncio.gather(*(pid() for _ in range(5)))}
    assert len(pids) == 1, pids
    with psycopg.connect(base, autocommit=True) as c:
        c.execute("SELECT pg_terminate_backend(%s)", [*pids])
    assert (await pid())[0]["p"] not in pids


asyncio.run(main())
with psycopg.connect(base, autocommit=True) as c:
    c.execute("DROP DATABASE actions_test WITH (FORCE)")
