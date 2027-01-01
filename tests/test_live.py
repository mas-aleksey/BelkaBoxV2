"""Разговор с главным агентом через панель: живые процессы, очередь, остановка, лимит, фоновые задачи, сон и пробуждение."""

import asyncio
import json

import box
from box import BOXES, MADE, REFUSE, Tab, agent, api, tool, until, write

import agents
import gateway
import live
import threads

MAIN = "main: {limits: {timeout_sec: %d}}\n"
write("w/workspace.yaml", MAIN % 60)
agent("w", "mail")

ASKED: list[dict] = []
GATES: dict[str, asyncio.Event] = {}  # текст → ответ ждёт, пока тест не откроет
REPLY: dict[str, list] = {}  # текст → ответы по порядку; кончились — «ответ: <текст>»


async def model(req):
    ASKED.append(req)
    if g := GATES.get(req["text"]):
        await g.wait()
    return REPLY[req["text"]].pop(0) if REPLY.get(req["text"]) else f"ответ: {req['text']}"


async def send(text, tid=None, **opts):
    return (await api("POST", "/api/send", json={"text": text, "agent": "w", **({"thread": tid} if tid else {}), **opts}))["thread"]


async def settled(tid, status="ok"):
    """Дождаться итога хода и вернуть разговор."""
    async def over():
        t = await threads.get(tid)
        return not live.queued(tid) and t["status"] != "running" and t
    t = await until(over)
    assert t["status"] == status, t
    return t


async def talk(text, tid=None, status="ok", **opts):
    tid = await send(text, tid, **opts)
    await settled(tid, status)
    return tid


async def asked(text, n=1):
    return (await until(lambda: len(x := [r for r in ASKED if r["text"] == text]) >= n and x))[-1]


def pool():
    return {c.tid for c in live.POOL["w"]}


async def running(n):
    """В контейнере агента живы ровно n процессов claude — сами, а не по учёту коробки."""
    await until(lambda: sum(p.returncode is None for p in BOXES["keep-w"]["procs"]) == n)


def gate(text):
    GATES[text] = asyncio.Event()
    return GATES[text]


async def conversation():
    # Новый разговор открывается сразу, ответ виден, пока пишется; процесс один на разговор.
    REPLY["привет"] = [{"result": "здравствуй", "pause": 1.5, "hint": " покажи логи "}]
    tid = await send("привет")
    tab = Tab(tid)
    await until(lambda: tab.draft == "здравствуй")
    t = await settled(tid)
    await until(lambda: tab.draft == "" and [(x["role"], x["text"]) for x in tab.feed] == [("prompt", "привет"), ("agent", "здравствуй")])
    await until(lambda: tab.meta["hint"] == "покажи логи" and tab.meta["thread"]["session"] == t["session"])
    first = ASKED[-1]
    assert first["cwd"] == "/workspace" and "--resume" not in first["argv"]

    # Модель и effort панели — командами тому же процессу; повтор того же выбора команд не шлёт.
    n = len(ASKED)
    for text in ("ещё", "и ещё"):
        await talk(text, tid, model="opus", effort="low")
    got = ASKED[n:]
    assert [json.loads(r["text"][8:]) for r in got if r["text"].startswith("control")] == [
        {"subtype": "set_model", "model": "opus"}, {"subtype": "apply_flag_settings", "settings": {"effortLevel": "low"}}], got
    assert {r["pid"] for r in got} == {first["pid"]} and (await threads.get(tid))["session"] == t["session"]
    await until(lambda: tab.meta["hint"] == "")
    return tid, tab


async def queue(tid, tab):
    # Сообщения — по одному; остановка обрывает только текущий ход, очередь идёт дальше сама.
    for stopped in (False, True):
        ASKED.clear()
        g = gate("долго")
        await send("долго", tid)
        await asked("долго")
        await send("раз", tid)
        await send("два", tid)
        last = gate("два")
        await until(lambda: tab.meta["queued"] == ["раз", "два"] and tab.meta["thread"]["status"] == "running")
        assert len(ASKED) == 1
        if stopped:
            assert [await api("POST", f"/api/threads/{tid}/stop") for _ in range(2)] == [{"ok": True}, {"ok": False}]
        else:
            g.set()
        await asked("два")
        assert (await threads.get(tid))["status"] == "running"  # и ход из очереди виден как работа
        last.set()
        await settled(tid)
        assert [r["text"] for r in ASKED] == ["долго", "раз", "два"], ASKED
        g.set()
    # остановленный «долго» отпущен последним и может дописать ответ после «два»
    await until(lambda: tab.meta["queued"] == [] and "ответ: два" in [x["text"] for x in tab.feed[-2:]])
    assert await api("POST", f"/api/threads/{tid}/stop") == {"ok": False}


async def limited(tid):
    # 429: тот же ход повторяется после паузы, человек ошибки не видит; остановили в паузе — повтора нет.
    busy = {"is_error": True, "api_error_status": 429, "result": "API Error: 429"}
    agents.PAUSE, REPLY["лимит"] = 0.5, [busy, busy]
    await talk("лимит", tid)
    assert len([r for r in ASKED if r["text"] == "лимит"]) == 3
    REPLY["лимит"] = [busy]
    await send("лимит", tid)
    await until(lambda: live.chat_of(tid).turns[0].get("tries"))
    assert await api("POST", f"/api/threads/{tid}/stop") == {"ok": True}
    await settled(tid)
    await asyncio.sleep(0.6)
    assert len([r for r in ASKED if r["text"] == "лимит"]) == 4


async def sleeping(tid):
    # Второй разговор — рядом с первым и новым запасным. Молчащий засыпает по-настоящему и просыпается с памятью.
    t2 = await talk("другой")
    await until(lambda: pool() == {tid, t2, None})
    await running(3)
    live.chat_of(tid).used -= live.IDLE_TTL + 1
    live.sweep()
    assert pool() == {t2, None}
    await running(2)
    session = (await threads.get(tid))["session"]
    await talk("вернулся", tid)
    r = await asked("вернулся")
    assert r["session"] == session and r["argv"][-2:] == ["--resume", session], r["argv"]
    return t2


async def background(tid, tab):
    # Пока идёт фоновая задача, разговор не усыпить: ни тишиной, ни нехваткой места, ни новым конфигом.
    REPLY["фоном"], g = [{"result": "запустил", "tasks": ["local_bash", "local_agent"]}], gate("фоновая задача")
    await talk("фоном", tid)
    pid, made = (await asked("фоном"))["pid"], len(MADE)
    await until(lambda: tab.meta["tasks"] == ["local_bash", "local_agent"])
    live.chat_of(tid).used -= live.IDLE_TTL + 1
    live.sweep()
    while live.evict("w"):
        pass
    write("w/workspace.yaml", MAIN % 50)
    await talk("ты тут?", tid)
    await until(lambda: None in pool() and live.POOL["w"][-1].proc)
    assert (await asked("ты тут?"))["pid"] == pid and len(MADE) == made
    # Закончилась — claude продолжает сам, обычным ходом: сообщение человека ждёт его итога.
    go_on = gate("задача закончилась")
    g.set()
    await asked("задача закончилась")
    await until(lambda: tab.meta["thread"]["status"] == "running" and tab.meta["tasks"] == [])
    await send("вдогонку", tid)
    await until(lambda: tab.meta["queued"] == ["вдогонку"])
    go_on.set()
    await settled(tid)
    await until(lambda: [x["text"] for x in tab.feed[-3:]] == ["ответ: задача закончилась", "вдогонку", "ответ: вдогонку"])

    # Затихло — новый конфиг: тот же разговор в новом процессе.
    await talk("после правки", tid)
    r = await asked("после правки")
    assert r["pid"] != pid and "--resume" in r["argv"], r

    # «Стоп» без хода останавливает фоновые задачи.
    REPLY["фоном"], g = [{"result": "запустил", "tasks": ["local_bash"]}], gate("фоновая задача")
    await talk("фоном", tid)
    await until(lambda: tab.meta["tasks"] == ["local_bash"])
    n = len([r for r in ASKED if r["text"] == "задача закончилась"])
    assert await api("POST", f"/api/threads/{tid}/stop") == {"ok": True}
    await until(lambda: tab.meta["tasks"] == [])
    g.set()
    assert await api("POST", f"/api/threads/{tid}/stop") == {"ok": False}
    assert len([r for r in ASKED if r["text"] == "задача закончилась"]) == n


async def task():
    # Главный завёл в разговоре задачу: человеку — текст ответа, а не JSON; дальше о состоянии спрашивает коробка.
    REPLY["подай заявку" + live.NEW] = ['Подал.\n{"status": "waiting", "key": "заявка", "task": "Заявка", "title": "ждёт ответа", "due": "2030-01-15"}']
    tid = await send("подай заявку", task=True)  # «+ Задача» на доске
    t = await settled(tid, "waiting")
    assert await asked("подай заявку" + live.NEW)
    assert (t["key"], t["title"], t["note"], str(t["due"])) == ("заявка", "Заявка", "ждёт ответа", "2030-01-15"), t
    tab = Tab(tid)
    await until(lambda: tab.feed and tab.feed[-1]["text"] == "Подал.")
    # Письмо от другого агента — в тот же разговор.
    token = gateway.issue("mail", {"agents": {"can_ask": ["w"]}})
    assert not (await tool(token, "dispatch_agent", agent="w", task="пришёл ответ", key="заявка"))[0]
    gateway.revoke(token)
    r = await until(lambda: next((r for r in ASKED if "пришёл ответ" in r["text"]), None))
    await settled(tid)
    assert r["text"] == "Задача от агента mail:\nпришёл ответ" + live.TASK, r["text"]
    await until(lambda: any(x["text"] == "Задача от агента mail:\nпришёл ответ" for x in tab.feed))


async def room(tid):
    # Памяти в контейнере мало или процессов слишком много — засыпает самый давний, запасной остаётся.
    t2 = await talk("второй")
    await talk("первый снова", tid)
    await until(lambda: len(live.POOL["w"]) == 3 and all(c.proc for c in live.POOL["w"]))
    box.MEMORY[0] = box.MEMORY[1] - 100 * 2**20
    t3 = await talk("третий")
    await until(lambda: t2 not in pool() and {tid, t3, None} == pool())
    box.MEMORY[0] = 0
    live.MAX_LIVE = 2
    live.tidy("w")
    assert pool() == {t3, None}
    live.MAX_LIVE = 12


async def broken(tid):
    # Процесс умер — ошибка с его stderr в разговоре; следующее сообщение поднимает новый.
    REPLY["умри"] = [{"die": "segfault"}]
    t = await threads.get(await talk("умри", tid, "error"))
    assert "Ответ оборван" in t["error"] and "segfault" in t["error"] and tid not in pool(), t
    t = await threads.get(await talk("жив?", tid))
    assert t["error"] is None
    # Срок хода вышел — процесс снят, даже если он не отвечает.
    write("w/workspace.yaml", MAIN % 1)
    g = gate("завис")
    t = await threads.get(await talk("завис", tid, "error"))
    assert "Ответ оборван" in t["error"] and tid not in pool(), t
    g.set()
    write("w/workspace.yaml", MAIN % 60)

    # Настройки сломали посреди хода — и он, и следующий в очереди доходят до ответа.
    tid, g = await talk("новый"), gate("правлю настройки")
    await send("правлю настройки", tid)
    await asked("правлю настройки")
    await send("следом", tid)
    write("w/workspace.yaml", "main: {")
    g.set()
    await settled(tid)
    assert await asked("следом")
    write("w/workspace.yaml", MAIN % 60)

    # Непонятное событие от claude — ошибка в разговоре, и сам процесс не остаётся работать без присмотра.
    REPLY["мусор"] = [{"type": "stream_event"}]
    t = await threads.get(await talk("мусор", tid, "error"))
    assert "Ответ оборван" in t["error"] and tid not in pool(), t
    await until(lambda: all(c.proc for c in live.POOL["w"]))
    await running(len(live.POOL["w"]))

    # CLAUDE.md — ссылка наружу: коробка чужой файл не читает.
    md = agents.root("w") / "CLAUDE.md"
    md.symlink_to(write("other/keys.env", "K=1\n"))
    await api("POST", "/api/send", 500, json={"text": "привет", "agent": "w"})
    md.unlink()

    # Контейнер не поднялся — ошибка вместо вечного ожидания; неудавшийся запасной новому разговору не достаётся.
    for c in list(live.POOL["w"]):
        c.stop()
    REFUSE["incus"] = lambda parts: "Incus лежит"
    t = await threads.get(await talk("есть кто?", status="error"))
    assert "Агент не запустился" in t["error"] and "Incus лежит" in t["error"], t
    del REFUSE["incus"]
    tid = await talk("после сбоя")
    # Разговор удалён — процесса нет.
    assert tid in pool()
    await api("DELETE", f"/api/threads/{tid}")
    assert tid not in pool()


async def test():
    box.model = model
    await box.start()
    tid, tab = await conversation()
    await queue(tid, tab)
    await limited(tid)
    await sleeping(tid)
    await background(tid, tab)
    await room(tid)
    await task()
    await broken(tid)

box.run(test)
