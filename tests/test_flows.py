"""Прогоны фоновых агентов на всей коробке: preflight и курсор, итог, лимиты, диски и окружение, очередь и остановка,
передача задач, расписания, рестарт, ночная очистка."""

import asyncio
import json
import os
import shutil
import time
from datetime import timedelta

import box
from box import BOXES, GROUP, LIMITS, MADE, WS, agent, api, idle, said, tell, tool, until, write

import actions
import agents
import flows
import gateway
import schedules
import threads

agents.PAUSE, agents.LIMITS_TTL = 1, 0  # между повторами после 429 — секунда, лимиты спрашивать каждый раз
CRON = 'trigger: {cron: "0 9 1 1 *"}\n'
STATES = WS / "w/workspace/staff/states"
CURSOR = STATES / "job/cursor"

agent("w", "job", CRON + "limits: {max_turns: 3, timeout_sec: 4}\n", "Разбери почту", """
import pathlib, sys
state, new = pathlib.Path("/state/cursor"), pathlib.Path("/workspace/files/inbox").read_text()
if new == "сбой":
    sys.exit("ящик не открылся")
if state.with_name("cursor.next").exists():
    sys.exit("курсор упавшего прогона")
state.with_name("cursor.next").write_text(new)
if not state.exists() or state.read_text() != new:
    print(new)
""")
agent("w", "probe", CRON + "repos: ro\n", "Осмотрись", """
import json, os, pathlib, sys
def can(d):
    try:
        pathlib.Path(d, "probe").write_text("x")
        return True
    except OSError:
        return False
print(json.dumps({"write": [d for d in ("/agent", "/state", "/workspace/files", "/workspace/repos") if can(d)],
                  "env": dict(os.environ), "setup": pathlib.Path("/root/made").exists(), "yaml": pathlib.Path("/workspace.yaml").exists()}))
""")
agent("w", "echo", CRON, "Инструкция echo")
write("w/workspace.yaml", "main: {permissions: {agents: {can_ask: ['*']}}}\nnetwork: incusbr-w\n")
write("w/workspace/CLAUDE.md", "Заказчик — W.\n")
write("w/workspace/.env", "A=ws\nB=ws\n")
write("w/workspace/staff/agents/probe/.env", "# c\nexport B=\"agent\"\nC='c'\nMCP_URL=x\nANTHROPIC_API_KEY=чужой\n")
write("w/workspace/repos/r/f", "")
write("w/workspace/setup.sh", "touch /root/made\n")
write("other/workspace.yaml", "main: {}\n")
write("other/workspace/setup.sh", "echo нет такого пакета >&2; exit 3\n")
agent("other", "stranger")

ASKED: list[dict] = []
ANSWERS: list = []  # ответы по порядку; кончились — «ответ». Функция получает запрос


def model(req):
    ASKED.append(req)
    a = ANSWERS.pop(0) if ANSWERS else "ответ"
    return a(req) if callable(a) else a


def flag(req, name):
    return req["argv"][req["argv"].index(name) + 1] if name in req["argv"] else None


async def journal(name):
    return await actions.q("SELECT * FROM runs WHERE name = %s ORDER BY id", f"agent-{name}")


async def trigger(name):
    await api("POST", f"/api/schedules/agent-{name}", json={"action": "run"})


async def run(name="job", inbox=None):
    """«Запустить сейчас»; возвращает новую запись журнала."""
    if inbox is not None:
        write("w/workspace/files/inbox", inbox)
    was = len(await journal(name))
    await trigger(name)
    return (await until(lambda: enough(name, was + 1)))[-1]


async def enough(name, n):
    rows = await journal(name)
    return len(rows) >= n and rows


def leftovers():
    return [n for n in BOXES if n.startswith("run-")]


async def cursors():
    r = await run(inbox="сбой")
    assert r["status"] == "error" and "ящик не открылся" in r["text"] and r["thread"] is None and not ASKED, r

    ANSWERS.append('сделал\n{"status": "ok", "message": "письмо разобрано", "summary": "одно письмо", "tags": ["апрув", 1]}')
    r = await run(inbox="письмо")
    assert (r["status"], r["text"], r["tags"]) == ("ok", "одно письмо", ["апрув", "1"]), r
    assert ASKED[0]["text"].startswith("Разбери почту\n\nНовое по проверке preflight:\nписьмо"), ASKED[0]["text"]
    post = said(GROUP)[-1]
    assert post["text"] == "письмо разобрано" and post["message_thread_id"], post
    assert CURSOR.read_text() == "письмо"

    # Нового нет: ни модели, ни сообщения, ни контейнера.
    r = await run()
    assert (r["status"], r["text"]) == ("skipped", "preflight: работы нет") and len(ASKED) == 1 and not leftovers(), (r, BOXES)

    # Прогон не удался — курсор на месте, и следующий прогон видит ту же работу.
    for answer, text in (({"is_error": True, "result": "API Error: 500"}, "API Error: 500"),
                         ({"subtype": "error_max_turns"}, "(max_turns 3)"), ({"die": "claude сломан"}, "claude сломан"),
                         ('{"status": "error", "message": "не вышло"}', "не вышло"), (lambda req: asyncio.sleep(9), "(timeout_sec 4)")):
        ANSWERS.append(answer)
        r = await run(inbox="второе")
        t = await threads.get(r["thread"])
        assert r["status"] == t["status"] == "error" and text in t["error"] and text in said(GROUP)[-1]["text"], (text, r, t)
        assert CURSOR.read_text() == "письмо" and not CURSOR.with_name("cursor.next").exists() and not leftovers(), text

    # Оборванный по времени разговор продолжается; ответ человека идёт мимо preflight и курсор не трогает.
    CURSOR.with_name("cursor.next").write_text("старый")
    ask = tell("продолжай", GROUP, int(post["message_thread_id"]), said(GROUP)[-1]["id"])
    await until(lambda: said(GROUP)[-1]["text"] == "ответ")
    await idle()
    assert ASKED[-1]["text"].startswith("продолжай\n") and flag(ASKED[-1], "--resume") == t["session"], ASKED[-1]
    assert json.loads(said(GROUP)[-1]["reply_parameters"])["message_id"] == ask
    t = await threads.get(t["id"])
    assert t["status"] == "ok" and t["error"] is None and CURSOR.with_name("cursor.next").read_text() == "старый", t
    # .next прогона, убитого до конца, в силу не вступает: preflight его не видит. Большой запрос доходит целиком.
    r = await run(inbox="я" * 200_000)
    assert r["status"] == "ok" and "я" * 200_000 in ASKED[-1]["text"], r
    assert [c["name"] for c in box.CALLS if c["method"] == "createForumTopic"].count("job") == 1  # тема у агента одна


async def limits():
    # Лимит исчерпан до старта: ни контейнера, ни preflight; после сброса прогон идёт сам.
    n, made, was = len(ASKED), len(MADE), len(await journal("job"))
    LIMITS.update({"status": "rejected", "reset": int(time.time()) + 2})
    r = await run(inbox="третье")
    assert r["status"] == "skipped" and r["text"].startswith("лимит исчерпан") and len(MADE) == made and len(ASKED) == n, r
    LIMITS.clear()
    r = (await until(lambda: enough("job", was + 2)))[-1]
    assert r["status"] == "ok" and len(ASKED) == n + 1, r

    # 429 посреди прогона: повтор без сообщения об ошибке, разговор один.
    n, posts = len(await actions.q("SELECT 1 FROM threads")), len(said())
    ANSWERS.append({"is_error": True, "api_error_status": 429, "result": "API Error: 429"})
    r = await run(inbox="четвёртое")
    assert r["status"] == "ok" and CURSOR.read_text() == "четвёртое" and [c["text"] for c in said()[posts:]] == ["ответ"], r
    assert len(await actions.q("SELECT 1 FROM threads")) == n + 1


async def surroundings():
    await until(lambda: "base-w" in BOXES and "build-w" not in BOXES)
    assert (await run("probe"))["status"] == "ok"
    req = ASKED[-1]
    seen = json.loads(req["text"].split("preflight:\n")[1].split("\n")[0])
    env = seen["env"]
    assert seen["write"] == ["/state"] and seen["setup"] and not seen["yaml"], seen
    assert (STATES / "probe/probe").exists() and req["cwd"] == "/agent"
    # Только свой .env, переменных главного нет; служебное и доступ к модели — поверх.
    assert "A" not in env and [env[k] for k in ("B", "C", "MCP_URL", "ANTHROPIC_API_KEY")] == ["agent", "c", box.GATEWAY + "/mcp", "key"], env
    assert flag(req, "--append-system-prompt") == "Заказчик — W." and flag(req, "--effort") is None and "--add-dir" not in req["argv"]
    assert flag(req, "--model") == "claude-haiku-9" and json.loads(flag(req, "--settings")) == {"cleanupPeriodDays": agents.CLAUDE_KEEP}
    made = [m for m in MADE if m["name"].startswith("run-probe")][-1]
    assert made["source"] == {"type": "copy", "source": "base-w"} and made["devices"]["eth0"]["network"] == "incusbr-w", made
    assert env["MCP_TOKEN"] not in gateway.RUNS  # токен живёт, пока идёт прогон

    # setup.sh другого воркспейса упал: человек видит ошибку, агенты работают без заготовки.
    assert any("setup.sh упал" in c["text"] and "нет такого пакета" in c["text"] for c in said()) and "base-other" not in BOXES

    # Модель и effort из панели; незнакомые не принимаются.
    posts = len(said())
    await api("POST", "/api/send", json={"agent": "echo", "text": "вопрос", "model": "opus", "effort": "high"})
    await until(lambda: "вопрос" in ASKED[-1]["text"])
    await idle()
    assert (flag(ASKED[-1], "--model"), flag(ASKED[-1], "--effort")) == ("claude-opus-9-1", "high")
    assert ASKED[-1]["text"].startswith("Инструкция echo\n\nСообщение человека:\nвопрос")
    assert len(said()) == posts  # ответ из панели читают в панели
    await api("POST", "/api/send", 400, json={"agent": "echo", "text": "x", "model": "gpt"})


class Gate:
    """Модель думает, пока тест не откроет: ANSWERS.append(gate)."""
    def __init__(self):
        self.asked, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self, req):
        self.asked.set()
        await self.go.wait()
        return "готово"


async def queue():
    # Прогон виден с начала; у одного агента — по очереди, другой агент не ждёт; письма ждут, расписание не копится.
    gate = Gate()
    ANSWERS.append(gate)
    was = len(await journal("echo"))
    await trigger("echo")
    await gate.asked.wait()
    now = flows.now("echo")
    assert now["stage"] == "work" and (await threads.get(now["thread"]))["status"] == "running", now
    n = len(ASKED)
    for text in ("раз", "два"):
        await api("POST", "/api/send", json={"thread": now["thread"], "text": text})
    assert await flows.waiting() == {now["thread"]: ["раз", "два"]}
    for _ in range(3):
        await trigger("echo")
    assert (await run("probe"))["status"] == "ok" and len(ASKED) == n + 1
    gate.go.set()
    await idle()
    texts = [a["text"].split("\n")[0] for a in ASKED[n + 1:]]
    assert texts == ["раз", "два"] and len(await journal("echo")) == was + 1, texts

    # «Остановить» в панели и /stop в теме: контейнера нет, в тему ничего, следующее сообщение идёт.
    async def panel(t):
        await api("POST", f"/api/threads/{t['id']}/stop")

    async def topic(t):
        tell("/stop", GROUP, (await threads.topic("echo")))
        await until(lambda: said()[-1]["text"] == "⏹ останавливаю")
    for how in (panel, topic):
        gate = Gate()
        ANSWERS.append(gate)
        was, posts = len(await journal("echo")), len(said())
        await trigger("echo")
        await gate.asked.wait()
        t = await threads.get(flows.now("echo")["thread"])
        await how(t)
        r = (await until(lambda: enough("echo", was + 1)))[-1]
        assert (r["status"], r["text"], r["tags"]) == ("ok", "остановлен человеком", ["остановлен"]) and not leftovers(), r
        assert (await threads.get(t["id"]))["status"] == "ok" and "готово" not in [c["text"] for c in said()[posts:]]
    assert await api("POST", "/api/schedules/agent-echo", json={"action": "stop"}) == {"ok": False}


async def delegation():
    # Главный передаёт задачу своему агенту, себе и чужому — отказ; журнал запусков видит только своих.
    got = {}

    async def ask(req):
        token = req["env"]["MCP_TOKEN"]
        for to in ("echo", "w", "stranger", "nobody"):
            got[to] = await tool(token, "dispatch_agent", agent=to, task="проверь письмо")
        got["runs"], got["alien"] = await tool(token, "ws_runs"), await tool(token, "ws_runs", agent="stranger")
        return "передал"
    n = len(ASKED)
    ANSWERS.append(ask)
    await flows.enqueue("w", "разберись")
    await until(lambda: len(ASKED) == n + 2)
    await idle()
    main, echo = ASKED[n:]
    assert [got[k][0] for k in ("echo", "w", "stranger", "nobody", "alien")] == [False, True, True, True, True], got
    assert "CrossWorkspace: w (w) → stranger (other)" in got["stranger"][1] and "CrossWorkspace" in got["alien"][1], got
    assert set(json.loads(got["runs"][1])) == {"w", "job", "probe", "echo"}, got["runs"]
    assert echo["text"].startswith("Инструкция echo\n\nЗадача от агента w:\nпроверь письмо"), echo["text"]
    # Главный работает во всей папке воркспейса, скилл коробки — только у него.
    assert main["cwd"] == "/workspace" and main["env"]["CLAUDE_CONFIG_DIR"] == "/workspace/staff/claude"
    assert flag(main, "--add-dir") == "/opt/box" and "files/uploads/" in flag(main, "--append-system-prompt")
    # С ключом — в разговор задачи: нет его — заводится, есть — продолжается, и видно, от кого текст.
    token = gateway.issue("job", {"agents": {"can_ask": ["echo", "w"]}})
    for text in ("письмо 1", "письмо 2"):
        ANSWERS.append('{"status": "waiting", "title": "ждёт ответа", "task": "Заявка", "message": "", "key": "Z1"}')
        assert not (await tool(token, "dispatch_agent", agent="echo", task=text, key=" Z1 "))[0]
        await until(lambda: ASKED[-1]["text"].partition("\n\nПоследней")[0].endswith(text))
        await idle()
    tid = await threads.by_key("echo", "Z1")
    assert flag(ASKED[-1], "--resume") == (await threads.get(tid))["session"] and ASKED[-1]["text"].startswith("Задача от агента job:\nписьмо 2")
    err, out = await tool(token, "agent_tasks", agent="echo")
    assert not err and [(t["key"], t["task"], t["now"], t["status"]) for t in json.loads(out)] == [("Z1", "Заявка", "ждёт ответа", "waiting")], out
    await threads.save(tid, "echo", 0, None, "ok")
    assert json.loads((await tool(token, "agent_tasks", agent="echo"))[1]) == []
    assert (await tool(token, "agent_tasks", agent="stranger"))[0]
    gateway.revoke(token)
    # Агенту без права инструмент не виден и не отвечает.
    token = gateway.issue("echo", agents.perms_of(agents.load("echo")))
    assert (await tool(token, "ws_runs"))[0] and (await tool(token, "dispatch_agent", agent="job", task="x"))[0]
    gateway.revoke(token)


async def parallel():
    """Разговоры параллельного агента идут одновременно, ходы в одном разговоре — по очереди."""
    agent("w", "par", CRON + "parallel: 2\n", "Веди тикет", """
import pathlib
pathlib.Path("/state/cursor.next").write_text("принят")
print(pathlib.Path("/workspace/files/news").read_text())
""")
    await flows.reload()
    cursor = STATES / "par/cursor"

    async def news(text):
        write("w/workspace/files/news", text)
        return await run("par")

    async def gates():
        two = [Gate(), Gate()]
        ANSWERS.extend(two)
        return two
    # Не JSON — ошибка preflight, курсор стоит; пустые новости — работы нет.
    r = await news("K1 a")
    assert r["status"] == "error" and "JSON" in r["text"] and not cursor.exists(), r
    r = await news('{"K1": " "}')
    assert (r["status"], r["text"]) == ("skipped", "preflight: работы нет"), r

    # Новость — в разговор своего ключа, "" — в новый; сразу не больше двух, третий ждёт.
    n, two = len(ASKED), await gates()
    r = await news('{"K1": "a", "K2": "b", "": "c"}')
    assert (r["status"], r["text"]) == ("skipped", "preflight → K1, K2, новый разговор") and cursor.read_text() == "принят", r
    for g in two:
        await g.asked.wait()
    await asyncio.sleep(1.5)
    assert len(ASKED) == n + 2 and len(flows.NOW) == 2, flows.NOW
    for g in two:
        g.go.set()
    await until(lambda: len(ASKED) == n + 3)
    await idle()
    starts = sorted(a["text"].split("\n\nПоследней")[0] for a in ASKED[n:])
    assert starts == [f"Веди тикет\n\n{agents.NEWS}\n{x}" for x in "abc"], starts
    k1, k2 = [await threads.by_key("par", k) for k in ("K1", "K2")]
    assert k1 and k2 and k1 != k2

    # Следующая новость и ответ человека — в ту же сессию по очереди; новый разговор берёт ключ из итога и не ждёт.
    n, gate = len(ASKED), Gate()
    ANSWERS.append(gate)
    await news('{"K1": "d"}')
    await gate.asked.wait()
    await api("POST", "/api/send", json={"thread": k1, "text": "ок"})
    ANSWERS.append('{"status": "waiting", "title": "ждёт апрува", "due": "2030-01-15", "task": "Ссылка на оплату", "message": "", "summary": "", "key": " K4 "}')
    new = (await api("POST", "/api/send", json={"agent": "par", "text": "возьми K4"}))["thread"]
    await until(lambda: threads.by_key("par", "K4"))
    assert await threads.by_key("par", "K4") == new and len(ASKED) == n + 2 and await flows.waiting() == {k1: ["ок"]}
    # Ждёт других: статус, имя задачи и фраза — в разговоре; новый прогон фразу и срок не стирает, новая фраза без срока — срока нет.
    await threads.save(new, "par", 0, None, "running")
    t = await threads.get(new)
    assert (t["title"], t["note"], str(t["due"])) == ("Ссылка на оплату", "ждёт апрува", "2030-01-15"), t
    await threads.save(new, "par", 0, None, "waiting", note="влито")
    assert (await threads.get(new))["due"] is None
    gate.go.set()
    await until(lambda: len(ASKED) == n + 3)
    await idle()
    session = (await threads.get(k1))["session"]
    assert ASKED[-1]["text"].startswith("ок\n") and [flag(ASKED[i], "--resume") for i in (n, -1)] == [session] * 2, ASKED[-1]

    # «Остановить» в разговоре — только его прогон.
    two = await gates()
    for t in (k1, k2):
        await api("POST", "/api/send", json={"thread": t, "text": "x"})
    for g in two:
        await g.asked.wait()
    assert await api("POST", f"/api/threads/{k1}/stop") == {"ok": True}
    await until(lambda: len(flows.NOW) == 1)
    assert flows.now("par")["thread"] == k2, flows.NOW
    assert await api("POST", f"/api/threads/{k2}/stop") == {"ok": True}
    await idle()

    # Ключ — у последнего назвавшего; прежний разговор больше никого не ждёт.
    await threads.save(k1, "par", 0, None, "need_human")
    await threads.save(k2, "par", 0, None, "ok", None, "K1")
    t = await threads.get(k1)
    assert await threads.by_key("par", "K1") == k2 and (t["key"], t["status"]) == (None, "ok"), t
    write("w/workspace/staff/agents/par/agent.yaml", "parallel: 0\n")
    try:
        agents.load("par")
    except ValueError as e:
        assert "parallel" in str(e)
    else:
        raise AssertionError("parallel: 0 принят")
    shutil.rmtree(WS / "w/workspace/staff/agents/par")
    await flows.reload()


async def timetable():
    async def listing():
        return {s["name"]: s for s in await api("GET", "/api/schedules")}
    # Пауза переживает правку агента, «запустить сейчас» её не снимает.
    await api("POST", "/api/schedules/agent-echo", json={"action": "pause"})
    f = write("w/workspace/staff/agents/echo/agent.yaml", 'trigger: {cron: "30 8 * * *"}\n')
    flows.schedule_all()
    assert (await run("echo"))["status"] == "ok"
    s = (await listing())["agent-echo"]
    assert (s["cron"], s["status"], s["next"]) == ("30 8 * * *", "PAUSED", None), s
    await api("POST", "/api/schedules/agent-echo", json={"action": "resume"})
    s = (await listing())["agent-echo"]
    assert "T08:30" in s["next"].replace(" ", "T") and s["last"]["status"] == "ok", s
    # Полфайла — расписание остаётся; cron убрали или папки нет — уходит.
    f.write_text("limits: {max_turns: 0}\n")
    flows.schedule_all()
    assert "agent-echo" in await listing()
    f.write_text("model: haiku\n")
    shutil.rmtree(WS / "w/workspace/staff/agents/probe")
    flows.schedule_all()
    assert set(await listing()) == {"agent-job", "purge", "agent-w", "agent-other"}  # у главных — разбор дня

    # Кривой agent.yaml — ошибка хода в разговоре и в теме, а не молчание.
    t = (await actions.q("SELECT id FROM threads WHERE agent = 'echo' ORDER BY id DESC LIMIT 1"))[0]["id"]
    f.write_text("limits: {max_turns: 0}\n")
    await flows.enqueue("echo", "привет", t)
    await until(lambda: "Прогон упал" in said()[-1]["text"])
    await idle()
    t = await threads.get(t)
    assert t["status"] == "error" and "limits.max_turns" in t["error"], t
    f.write_text("model: haiku\nretention_days: 3\n")


async def cleaning():
    async def talk(who, days, status="ok", journal_only=False):
        sid = f"s{next(ids)}"
        f = write(f"w/workspace/staff/states/{who}/.claude/projects/-agent/{sid}.jsonl", "")
        os.utime(f, (time.time() - days * 86400,) * 2)
        if not journal_only:
            await actions.q("INSERT INTO threads (agent, thread_id, session, status, updated_at) "
                            "VALUES (%s, 0, %s, %s, now() - %s * interval '1 day')", who, sid, status, days)
        return sid, f
    ids = iter(range(100))
    old, fresh, asks, waits = await talk("echo", 4), await talk("echo", 2), await talk("echo", 4, "need_human"), await talk("echo", 4, "waiting")
    kept = await talk("echo", 4)
    await actions.q("UPDATE threads SET archived = true WHERE session = %s", kept[0])
    card, lost, ghost, ghost_new = await talk("echo", 4), await talk("echo", 4, journal_only=True), await talk("gone", 20), await talk("gone", 10)
    await actions.q("INSERT INTO pending_actions (agent, tool, payload, summary, status, thread_id, session) "
                    "VALUES ('echo', 'send_telegram', '{}', 's', 'pending', 0, %s)", card[0])
    memory = write("w/workspace/staff/states/echo/.claude/projects/-agent/memory/m.md", "")
    sub = write(f"w/workspace/staff/states/echo/.claude/projects/-agent/{old[0]}/sub.jsonl", "")
    await actions.q("UPDATE runs SET started = now() - interval '40 days' WHERE name = 'agent-probe'")
    shot, new_shot, outside = [write(f, "") for f in ("w/workspace/.playwright-mcp/a.png", "w/workspace/.playwright-mcp/b.png",
                                                      "other/workspace/files/c.png")]
    for f in (shot, outside):
        os.utime(f, (time.time() - 8 * 86400,) * 2)
    (link := new_shot.with_name("link.png")).symlink_to(outside)
    flows.HISTORY = timedelta(0)
    await api("POST", "/api/schedules/purge", json={"action": "run"})
    done, = await until(lambda: actions.q("SELECT * FROM runs WHERE name = 'purge'"))
    assert done["status"] == "ok" and "разговоров 2, сессий без разговора 1" in done["text"], done
    assert (shot.exists(), new_shot.exists(), link.exists()) == (False, True, True)
    left = {r["session"] for r in await actions.q("SELECT session FROM threads")}
    for (sid, f), stays in ((old, 0), (fresh, 1), (kept, 1), (asks, 1), (waits, 1), (card, 1), (ghost, 0), (ghost_new, 1)):
        assert (sid in left, f.exists()) == (stays, stays), (sid, stays)
    assert not lost[1].exists() and not sub.exists() and memory.exists() and not await journal("probe") and await journal("job")
    assert {w.name for w in await flows.DBOS.list_workflows_async(status="SUCCESS")} == {"purge"}


async def test():
    box.model = model
    # Коробка упала посреди прогона: его контейнер убран, разговор не «работает» вечно; чужой контейнер цел.
    for f in (actions, threads):
        await f.init()
    dead = await threads.save(None, "echo", 0, "s", "running")
    for n in ("run-echo-1", "foreign"):
        BOXES[n] = {"status": "Running", "config": {}, "devices": {}, "ephemeral": True, "procs": []}
    await box.start()
    assert "run-echo-1" not in BOXES and "foreign" in BOXES and (await threads.get(dead))["status"] == "ok"
    for part in (cursors, limits, surroundings, queue, delegation, parallel, timetable, cleaning):
        await part()
        print(part.__name__, flush=True)

box.run(test)
