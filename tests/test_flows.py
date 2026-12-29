"""Постоянная тема агента без сети: прогон → тема → ответ реплаем → та же сессия.

Запуск: python3 tests/test_flows.py. DBOS на SQLite; claude, Telegram и таблицы threads — фейки.
"""

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
os.environ.setdefault("TG_CHAT_ID", "-100")

from dbos import DBOS  # noqa: E402

import actions  # noqa: E402
import agents  # noqa: E402
import flows  # noqa: E402
import schedules  # noqa: E402
import tg  # noqa: E402
import threads  # noqa: E402

LOG: list[str] = []
RUNS: list[tuple] = []
TOPICS: dict = {}
THREADS: dict = {}
busy = set()


async def fake_run(name, prompt, session, opts=None, begin=None):
    if name in busy:
        LOG.append("overlap")  # assert в шаге уронил бы только workflow
    busy.add(name)
    await asyncio.sleep(0.3)
    busy.discard(name)
    LOG.append(f"run {name} {prompt} {session}" + (f" {opts}" if opts else ""))
    msg = "" if prompt == "тихо" else f"echo:{prompt}"
    return {"status": "ok", "message": msg, "summary": "", "session": session or f"s{len(LOG)}"}


async def fake_open_topic(name):
    LOG.append(f"topic {name}")
    return 7


async def fake_post(agent, thread, text, reply_to=None):
    LOG.append(f"post {thread} {text} {reply_to}")
    return [100 + len(LOG)]


async def set_topic(a, t):
    TOPICS[a] = t


async def save(tid, agent, thread, session, status, error=None):
    tid = tid or len(THREADS) + 1
    THREADS.setdefault(tid, {"msg_ids": []}).update(session=session, agent=agent, status=status, error=error)
    return tid


async def add_msgs(tid, ids):
    THREADS[tid]["msg_ids"] += ids


async def get(tid):
    return THREADS.get(tid)


async def no_actions(ids, thread, session):
    return []


async def same(session, text):
    return text


agents.run, tg.open_topic, tg.post = fake_run, fake_open_topic, fake_post
tg.bot = True
threads.topic, threads.set_topic, threads.save = lambda a: asyncio.sleep(0, TOPICS.get(a)), set_topic, save
threads.add_msgs, threads.get = add_msgs, get
actions.attach, actions.take_edits = no_actions, same  # pending_actions — в test_actions
agents.load = lambda n: {"dm": n == "asst", "prompt": "P"}
tg.chat_of = lambda n: 0 if n == "lone" else -100
tg.OWNER = 42
schedules.add = lambda name, started, status, text, thread=None, tags=None: asyncio.sleep(0, RUNS.append((name, status, text, thread)))


async def drain():
    for _ in range(200):
        await asyncio.sleep(0.1)
        if not await DBOS.list_queued_workflows_async():
            return
    raise AssertionError(f"очередь не опустела\n{LOG}")


async def main():
    DBOS(config={"name": "test", "system_database_url": f"sqlite:///{tempfile.mkdtemp()}/dbos.sqlite",
                 "application_version": "1"})
    DBOS.launch()
    await flows.init()

    await flows.scheduled(datetime(2026, 12, 17, 10), "echo")
    await drain()
    assert LOG == ["run echo None None", "topic echo", "post 7 echo:None None"], LOG
    assert THREADS[1]["msg_ids"] == [103], THREADS
    assert RUNS == [("agent-echo", "ok", "echo:None", 1)], RUNS  # прогон по триггеру — в журнал расписания

    # Ответ реплаем: --resume той же сессии, ответ реплаем на сообщение человека. Тема та же.
    await flows.enqueue("echo", "раз", 1, 555, wf_id="tg-1")
    await flows.enqueue("echo", "раз", 1, 555, wf_id="tg-1")  # повтор апдейта Telegram — не второй прогон
    await drain()
    assert LOG[3:] == ["run echo раз s1", "post 7 echo:раз 555"], LOG
    assert len(RUNS) == 1, RUNS  # ответ человека — не запуск расписания

    # Пустой message и ответ из панели (quiet) в тему не идут.
    del LOG[:]
    await flows.enqueue("echo", "тихо", 1)
    await flows.enqueue("echo", "из панели", 1, quiet=True, opts={"model": "opus", "effort": "high"})
    await flows.enqueue("other", "x", 1)
    await drain()
    assert [x for x in LOG if x.startswith("post")] == ["post 7 echo:x None"], LOG
    assert "run echo из панели s1 {'model': 'opus', 'effort': 'high'}" in LOG, LOG  # выбор панели — до прогона
    assert "overlap" not in LOG and LOG.count("topic echo") == 0 and "topic other" in LOG, LOG

    # Прогон виден, пока идёт: разговор заведён до итога, итог — в ту же строку. Сообщение ждёт, пока прогон не начат.
    async def seen_run(name, prompt, session, opts=None, begin=None):
        if prompt:
            LOG.append(await flows.waiting())
        await begin(session or "new")
        LOG.append((len(THREADS), THREADS[max(THREADS)]["status"], THREADS[1]["status"], await flows.waiting()))
        return {"status": "need_human", "message": "", "summary": "", "session": session or "new"}
    del LOG[:]
    running = lambda sql: asyncio.sleep(0, [{"id": i} for i, t in THREADS.items() if t["status"] == "running"])
    agents.run, real_q, actions.q, n = seen_run, actions.q, running, len(THREADS)
    await flows.enqueue("echo", None)
    await drain()
    assert LOG == [(n + 1, "running", "ok", {})] and THREADS[n + 1]["status"] == "need_human" and len(THREADS) == n + 1, (LOG, THREADS)
    del LOG[:]
    await flows.enqueue("echo", "ещё", 1)
    await flows.enqueue("echo", "и ещё", 1)
    await drain()
    assert LOG[0] == {1: ["ещё", "и ещё"]} and LOG[1][2:] == ("running", {1: ["и ещё"]}), LOG
    # 429 посреди прогона, а после паузы работы уже нет: разговор не остаётся «работающим».
    agents.PAUSE, left = 1, [1]
    async def limited(name, prompt, session, opts=None, begin=None):
        if not left:
            return {"skipped": True, "rc": 0, "err": ""}
        left.pop()
        await begin("lim")
        return {"status": "error", "summary": "API", "message": "429", "limited": True, "session": "lim"}
    agents.run = limited
    await flows.enqueue("echo", None)
    await drain()
    assert THREADS[n + 2]["status"] == "ok" and len(THREADS) == n + 2, THREADS
    # «Остановить»: до модели — разговора нет, посреди работы — разговор закрыт, в тему ничего, в журнале метка.
    async def long(name, prompt, session, opts=None, begin=None):
        if name == "works":
            await begin("half")
        await asyncio.sleep(60)
    agents.run, n = long, len(THREADS)
    del LOG[:], RUNS[:]
    for name, stage, tid in ("echo", "check", None), ("works", "work", n + 1):
        await flows.enqueue(name, None)
        while (flows.NOW.get(name) or {}).get("stage") != stage:
            await asyncio.sleep(0.1)
        assert flows.NOW[name]["thread"] == tid, flows.NOW
        flows.stop(name)
        flows.stop(name)  # второй клик не мешает контейнеру убраться
        await drain()
        assert RUNS.pop() == (f"agent-{name}", "ok", "остановлен человеком", tid) and name not in flows.NOW, RUNS
    # По расписанию — одна незаконченная копия на агента, письма встают в очередь всегда.
    for _ in range(3):
        await flows.scheduled(datetime(2026, 12, 17, 10), "echo")
    await flows.enqueue("echo", None)
    assert len(await DBOS.list_queued_workflows_async(queue_name="agents")) == 2
    # /stop в теме агента — то же, что «Остановить» в панели.
    said, tg.ALLOWED, threads.find = [], {1}, lambda *a: asyncio.sleep(0, {"id": 1, "agent": "echo"})
    m = SimpleNamespace(from_user=SimpleNamespace(id=1), reply_to_message=None, chat=SimpleNamespace(id=-100), message_thread_id=7,
                        reply=lambda text: asyncio.sleep(0, said.append(text)))
    agents.names = lambda: []
    for _ in range(2):
        while "echo" not in flows.TASKS:
            await asyncio.sleep(0.1)
        await tg.stop(m)
        while flows.NOW.get("echo", {}).get("stage") == "stop":
            await asyncio.sleep(0.05)
    await drain()
    assert said == ["⏹ останавливаю"] * 2 and len(RUNS) == 2, (said, RUNS)
    flows.stop("echo")  # прогона нет — нечего останавливать
    assert LOG == [] and len(THREADS) == n + 1 and THREADS[n + 1]["status"] == "ok", (LOG, THREADS)
    agents.run, actions.q = fake_run, real_q
    del RUNS[:]

    # Ассистент: новый разговор от человека получает PROMPT.md, ответ — в личку владельца, без темы.
    del LOG[:]
    await flows.enqueue("asst", "привет")
    await drain()
    assert LOG == ["run asst P\n\nСообщение человека:\nпривет None", "post 42 echo:P\n\nСообщение человека:\nпривет None"], LOG
    # У коробки нет группы — фоновый агент пишет туда же, темы не открывает.
    del LOG[:]
    await flows.enqueue("lone", "x")
    await drain()
    assert len(LOG) == 2 and LOG[1].startswith("post 42 "), LOG

    # Telegram не дал открыть тему: разговор всё равно сохранён, в тему ничего, тема не запомнена.
    del LOG[:]
    async def no_rights(name):
        raise RuntimeError("not enough rights to create a topic")
    tg.open_topic = no_rights
    n = len(THREADS)
    await flows.enqueue("shop", "привет")
    await drain()
    assert len(THREADS) == n + 1 and THREADS[n + 1]["session"], THREADS
    assert not [x for x in LOG if x.startswith("post")] and "shop" not in TOPICS, LOG
    tg.open_topic = fake_open_topic

    # Прогон упал исключением: ход не падает — ошибка в тему, в разговор (для панели) и в журнал.
    del LOG[:], RUNS[:]
    async def crash(*a, **k):
        raise OSError("incus лёг")
    agents.run = crash
    await flows.enqueue("echo", "упади", 1, 556)
    await flows.scheduled(datetime(2026, 12, 17, 11), "echo")
    await drain()
    for _ in range(30):  # scheduled ставит turn в очередь не сразу
        if RUNS:
            break
        await asyncio.sleep(0.1)
        await drain()
    assert LOG[0] == "post 7 Прогон упал: OSError: incus лёг 556", LOG
    assert THREADS[1]["status"] == "error" and THREADS[1]["error"] == "Прогон упал: OSError: incus лёг", THREADS[1]
    assert RUNS == [("agent-echo", "error", "Прогон упал: OSError: incus лёг", len(THREADS))], RUNS
    agents.run = fake_run
    await flows.enqueue("echo", "снова", 1)
    await drain()
    assert THREADS[1]["error"] is None, THREADS[1]  # следующий ход стирает ошибку

    # dispatch_agent: прогон получателя в очереди, в промпте — от кого задача; себе и без права — отказ.
    del LOG[:]
    agents.names = lambda: ["echo", "mail"]
    ctx = {"agent": "mail", "perms": {"agents": {"can_ask": ["echo", "mail"]}}}
    assert await agents.dispatch_agent(ctx, {"agent": "echo", "task": "письмо gmail/INBOX 7/5"}) == {"queued": "echo"}
    for bad in ("mail", "nope", "other"):
        try:
            await agents.dispatch_agent(ctx, {"agent": bad, "task": "x"})
            raise AssertionError(bad)
        except (ValueError, agents.gateway.Denied):
            pass
    await drain()
    assert LOG[0] == "run echo P\n\nЗадача от агента mail:\nписьмо gmail/INBOX 7/5 None", LOG

    # Расписание агента, у которого cron убрали, удаляется; у агента с кривым agent.yaml — остаётся.
    real_ws, agents.WS = agents.WS, Path(tempfile.mkdtemp())
    (agents.WS / "w/workspace/staff/agents/bro").mkdir(parents=True)
    (agents.WS / "w/workspace/staff/agents/bro/agent.yaml").write_text("limits: {x: 0}\n")
    DBOS.apply_schedules([{"schedule_name": f"agent-{n}", "workflow_fn": flows.scheduled, "schedule": "0 9 * * *"}
                          for n in ("old", "bro")])

    def load(n):
        if n == "bro":
            raise ValueError("limits.x")
        return {"cron": "0 9 * * *" if n == "new" else None, "mail": []}
    agents.names, agents.load = lambda: ["old", "new", "bro"], load
    flows.schedule_all()
    assert sorted(x["schedule_name"] for x in DBOS.list_schedules()) == ["agent-bro", "agent-new", "purge"]
    DBOS.delete_schedule("agent-bro")
    agents.WS = real_ws

    # Ночная очистка: разговоры — по сроку своего агента, известного или уже без папки; файлы сессий без
    # разговора — тем же сроком; история DBOS — вся законченная старше HISTORY (здесь 0 — всё, кроме самой очистки).
    calls, forgot = [], []

    sqls = []

    async def fake_q(sql, *args):
        sqls.append(sql)
        return [{"session": "kept"}] if "session" in sql else [{"agent": "new"}, {"agent": "gone"}]

    async def fake_delete(where, *args):
        calls.append(args)
        return [{"agent": args[0], "session": f"s-{args[0]}"}]

    agents.load = lambda n: {"retention_days": 3}
    agents.stale, flows.HISTORY = lambda n, days: {"kept", f"lost-{n}-{days}"} if n == "new" else set(), timedelta(0)
    actions.q, threads.delete, agents.forget = fake_q, fake_delete, lambda a, s: forgot.append(s)
    assert len(await DBOS.list_workflows_async(status="SUCCESS")) > 5
    await flows.purge(datetime(2026, 12, 18, 4), None)
    assert calls == [("new", 3), ("gone", agents.RETENTION)] and forgot == ["s-new", "s-gone", "lost-new-3"], (calls, forgot)
    left = [w.name for w in await DBOS.list_workflows_async(status="SUCCESS")]
    assert left == ["purge"], left  # сама очистка: её запись уйдёт следующей ночью
    assert any(x.startswith("DELETE FROM runs") for x in sqls), sqls
    assert RUNS[-1][:2] == ("purge", "ok") and RUNS[-1][2].startswith("удалено: разговоров 2, сессий без разговора 1, запусков "), RUNS

    # Лимит исчерпан: в журнал «пропущен», в тему ничего; тот же прогон повторяется после сброса.
    del LOG[:], RUNS[:]
    real_run = agents.run
    answers = [{"skipped": True, "closed": "исчерпаны", "retry": 1}, {"skipped": True, "rc": 0, "err": ""}]
    agents.run = lambda *a, **k: asyncio.sleep(0, answers.pop(0))
    await flows.scheduled(datetime(2026, 12, 18, 10), "mail")
    await drain()
    for _ in range(30):
        if not answers:
            break
        await asyncio.sleep(0.1)
    await drain()
    assert [r[1:3] for r in RUNS] == [("skipped", "лимит исчерпан: исчерпаны"), ("skipped", "preflight: работы нет")], RUNS
    assert LOG == [] and not answers, LOG

    # Ответ API 429 (limited): ошибка не доставляется, прогон повторяется через agents.PAUSE.
    del LOG[:], RUNS[:]
    agents.PAUSE = 1
    answers = [{"status": "error", "summary": "API", "message": "429", "limited": True, "actions": []},
               {"skipped": True, "rc": 0, "err": ""}]
    await flows.scheduled(datetime(2026, 12, 18, 11), "mail")
    await drain()
    for _ in range(40):
        if not answers:
            break
        await asyncio.sleep(0.1)
    await drain()
    assert [r[1:3] for r in RUNS] == [("skipped", "preflight: работы нет")] and LOG == [] and not answers, (RUNS, LOG)
    agents.run = real_run

    # Пауза: «запустить сейчас» прогоняет и паузу не снимает; пауза переживает apply_schedules.
    agents.load = lambda n: {"dm": False, "prompt": "P", "cron": "0 9 * * *" if n == "new" else None, "mail": ["gmail"], "retention_days": 1}
    del RUNS[:]
    DBOS.pause_schedule("agent-new")
    flows.schedule_all()
    await asyncio.to_thread(DBOS.trigger_schedule, "agent-new")
    await drain()
    for _ in range(50):  # scheduled ставит turn в очередь не сразу
        if RUNS:
            break
        await asyncio.sleep(0.1)
        await drain()
    assert [r[:2] for r in RUNS] == [("agent-new", "ok")], RUNS
    assert DBOS.get_schedule("agent-new")["status"] == "PAUSED"
    DBOS.resume_schedule("agent-new")
    actions.q = lambda sql, *a: asyncio.sleep(0, [{"status": "ok"}])
    got = {x["name"]: x for x in await schedules.listing()}
    assert got["agent-new"]["status"] == "ACTIVE" and got["agent-new"]["next"].hour == 9, got
    assert got["agent-new"]["last"] == {"status": "ok"} and got["purge"]["title"] == "Очистка", got
    assert got["agent-old"]["status"] == "PAUSED" and got["agent-old"]["next"] is None, got  # только почта: пауза из своей таблицы

    print("ok")
    os._exit(0)


if __name__ == "__main__":
    asyncio.run(main())
