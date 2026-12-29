"""Живые процессы разговора без Incus и без модели: python3 tests/test_live.py.

Фейковый процесс отвечает на каждое сообщение stdin как claude stream-json: init, поток текста, result.
"""

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
tmp = Path(tempfile.mkdtemp())
os.environ.update(WORKSPACES_DIR=str(tmp))
(tmp / "w").mkdir()

import actions  # noqa: E402
import agents  # noqa: E402
import flows  # noqa: E402
import live  # noqa: E402
import threads  # noqa: E402

CFG = {"main": True, "resident": False, "dm": False, "notes": [], "limits": {"timeout_sec": 5, "max_turns": 3, "memory_mb": 512},
       "access": None, "model": "haiku", "effort": None, "workspace": "w", "permissions": {}, "prompt": "P",
       "state": Path("/nonexistent")}
THREADS, DONE, PROCS, KEEPS = {}, [], [], []
BUSY = []  # просили ли keep не трогать контейнер
DOWN = []  # непустой — контейнер не поднимается
FREE = [2048]  # свободно в keep-контейнере, МБ


class Proc:
    def __init__(self, cmd):
        self.cmd, self.got, self.err, self.q = cmd, [], "", asyncio.Queue()
        self.limited = False
        self.session = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        PROCS.append(self)

    async def write(self, data):
        m = json.loads(data)
        self.got.append(m)
        if m.get("request", {}).get("subtype") == "interrupt":  # как claude: оборванный ход — result с ошибкой
            return self.q.put_nowait({"type": "result", "subtype": "error_during_execution", "is_error": True})
        if m.get("request", {}).get("subtype") == "stop_task":
            return self.tasks()
        if m["type"] != "user":
            return
        self.session = self.session or f"s{PROCS.index(self) + 1}"
        self.init()
        text = m["message"]["content"]
        if text.endswith("лимит") and not self.limited:  # первый раз — 429 от API, повтор проходит
            self.limited = True
            return self.q.put_nowait({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
                                      "result": "API Error: Request rejected (429)"})
        if text.endswith("умри"):
            return self.q.put_nowait(None)
        self.q.put_nowait({"type": "stream_event", "event": {"type": "message_start"}})
        for w in ("о", "к"):
            self.q.put_nowait({"type": "stream_event",
                               "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": w}}})
        if text.endswith("фоном"):
            self.tasks("local_bash", "local_agent")
        if text.endswith("долго"):
            return  # ответа нет, пока не остановят
        if text.endswith("медленно"):
            await asyncio.sleep(0.2)  # следующее сообщение приходит, пока этот ход идёт
        self.q.put_nowait({"type": "result", "subtype": "success", "result": f"ответ:{text[-6:]}"})
        if text.endswith("подсказка"):
            self.q.put_nowait({"type": "prompt_suggestion", "suggestion": " покажи логи "})

    def init(self):
        self.q.put_nowait({"type": "system", "subtype": "init", "session_id": self.session})

    def tasks(self, *types):
        self.q.put_nowait({"type": "system", "subtype": "background_tasks_changed",
                           "tasks": [{"task_id": t, "task_type": t} for t in types]})

    async def chunks(self):
        while (e := await self.q.get()) is not None:
            yield (json.dumps(e) + "\n").encode()

    async def close(self):
        self.q.put_nowait(None)

    kill = close


class Incus:
    async def keep(self, agent, memory, files, disks, network=None, image="agent-base", busy=False):
        if DOWN:
            raise RuntimeError(DOWN[0])
        KEEPS.append(memory)
        BUSY.append(busy)
        return "keep-" + agent

    async def memory(self, name):
        return (2048 - FREE[0]) * 2**20, 2048 * 2**20

    async def spawn(self, name, cmd, env, cwd):
        return Proc(cmd)


sys.modules["incus"] = types.SimpleNamespace(Incus=Incus)
agents.load = lambda n: dict(CFG)
agents.REREAD = float("inf")  # каталог моделей — в сеть
agents.access = lambda n: {"kind": "key", "key": "k", "url": "https://pool.example:8443", "host": "pool.example"}
agents.plan = lambda a, key, token: {"env": {}, "files": {}, "disks": {}, "flags": ["--model", a["model"]], "cwd": "/workspace",
                                         "network": None, "image": "agent-base"}


async def save(tid, agent, thread, session, status):
    tid = tid or len(THREADS) + 1
    t = THREADS.setdefault(tid, {"id": tid, "agent": agent, "session": None})
    t["session"] = session or t["session"]
    t["status"] = status
    return tid


threads.save, threads.get = save, lambda tid: asyncio.sleep(0, THREADS.get(tid))
threads.topic = lambda a: asyncio.sleep(0, 7)
actions.take_edits = lambda s, text: asyncio.sleep(0, text)
flows.deliver = lambda tid, name, r, reply_to, quiet: asyncio.sleep(0, DONE.append((tid, r, reply_to, quiet)))
DRAFTS_SEEN = []


async def until(cond):
    for _ in range(100):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"не дождались\n{DONE}\n{[p.got for p in PROCS]}")


async def main():
    orig = live.notify
    live.notify = lambda: (DRAFTS_SEEN.append(dict(live.DRAFTS)), orig())

    live.tidy("boss")  # warm_all ходит в базу — тут один tidy
    await until(lambda: len(PROCS) == 1)
    spare = PROCS[0]
    assert KEEPS == [live.KEEP_MB] and BUSY == [False], (KEEPS, BUSY)

    # Новый разговор — в запасной процесс; PROMPT.md только перед первым сообщением.
    tid = await live.send("boss", "привет", quiet=True, opts={"model": "haiku"})
    await until(lambda: len(DONE) == 1)
    assert DONE[0][0] == tid and DONE[0][1]["message"] == "ответ:привет" and DONE[0][3], DONE
    assert DONE[0][1]["session"] == "s1" and THREADS[tid]["session"] == "s1", (DONE, THREADS)
    assert spare.got[0]["message"]["content"] == "P\n\nСообщение человека:\nпривет", spare.got
    assert any(d.get(tid) == "ок" for d in DRAFTS_SEEN), DRAFTS_SEEN
    assert tid not in live.DRAFTS
    await until(lambda: len(PROCS) == 2)  # взятый запасной — на его место новый

    # Тот же разговор — тот же процесс, без префикса; смена модели — set_model, effort None не трогается.
    await live.send("boss", "ещё", tid, reply_to=9, opts={"model": "sonnet", "effort": None})
    await until(lambda: len(DONE) == 2)
    assert spare.got[1]["request"] == {"subtype": "set_model", "model": "sonnet"}, spare.got
    assert spare.got[2]["message"]["content"] == "ещё" and DONE[1][2] == 9 and not DONE[1][3], spare.got
    assert len(PROCS) == 2

    # Сообщения разговора по одному: второе — в stdin после result первого.
    DONE.clear()
    await live.send("boss", "медленно", tid)
    assert live.queued(tid) == ["медленно"] and live.starting(tid)  # claude ещё не взял — ждёт в полосе
    await live.send("boss", "вдогонку", tid)
    await asyncio.sleep(0.05)
    assert live.queued(tid) == ["вдогонку"] and not live.starting(tid), live.queued(tid)
    assert [m["message"]["content"] for m in spare.got if m["type"] == "user"][-1] == "медленно"
    await until(lambda: len(DONE) == 2)
    assert [d[1]["message"] for d in DONE] == ["ответ:дленно", "ответ:огонку"], DONE

    # Подсказка следующей реплики приходит после result и живёт до начала следующего хода.
    DONE.clear()
    await live.send("boss", "подсказка", tid)
    await until(lambda: live.HINTS.get(tid) == "покажи логи")
    await live.send("boss", "дальше", tid)
    await until(lambda: len(DONE) == 2)
    assert tid not in live.HINTS, live.HINTS

    # Ответ API 429: ошибка в разговор не уходит, тот же ход повторяется через agents.PAUSE.
    DONE.clear()
    live.agents.PAUSE = 0.05
    await live.send("boss", "лимит", tid)
    await until(lambda: len(DONE) == 1)
    assert DONE[0][1]["message"] == "ответ:лимит" and DONE[0][1]["status"] == "ok", DONE
    assert sum(m["message"]["content"] == "лимит" for p in PROCS for m in p.got if m["type"] == "user") == 2

    # Остановка во время паузы после 429: ход не повторяется, итог — «остановлен».
    DONE.clear()
    live.agents.PAUSE = 0.2
    for p in PROCS:
        p.limited = False
    await live.send("boss", "лимит", tid)
    await asyncio.sleep(0.05)
    sent = sum(m["type"] == "user" for p in PROCS for m in p.got)
    assert await live.interrupt(tid)
    await until(lambda: len(DONE) == 1)
    assert DONE[0][1]["message"] == "⏹ Ход остановлен." and sum(m["type"] == "user" for p in PROCS for m in p.got) == sent, DONE

    # Остановка обрывает только текущий ход: очередь видна панели и идёт дальше сама.
    DONE.clear()
    await live.send("boss", "долго", tid)
    await live.send("boss", "раз", tid)
    await live.send("boss", "два", tid)
    await asyncio.sleep(0.05)
    assert live.queued(tid) == ["раз", "два"], live.queued(tid)
    assert await live.interrupt(tid) and not await live.interrupt(tid)  # повтор не шлёт второй interrupt
    await until(lambda: len(DONE) == 3)
    assert [d[1]["message"] for d in DONE] == ["⏹ Ход остановлен.", "ответ:раз", "ответ:два"], DONE
    assert DONE[0][1]["status"] == "ok" and live.queued(tid) == [] and not await live.interrupt(tid)

    # Второй новый разговор — в новый запасной; потолка в два процесса нет: живы оба разговора и запасной.
    DONE.clear()
    t2 = await live.send("boss", "другой")
    await until(lambda: len(DONE) == 1 and len(PROCS) == 3)
    chats = lambda: {c.tid: c for c in live.POOL["boss"]}
    assert set(chats()) == {tid, t2, None}, chats()

    # Тишина дольше IDLE_TTL — разговор засыпает, остальные живы.
    chats()[tid].used -= live.IDLE_TTL + 1
    live.sweep()
    assert set(chats()) == {t2, None}, chats()

    # Фоновые задачи держат разговор: ни тишина, ни нехватка места, ни новый конфиг его не закрывают.
    DONE.clear()
    await live.send("boss", "фоном", t2)
    await until(lambda: len(DONE) == 1)
    chat, proc = chats()[t2], next(p for p in PROCS if p.session == chats()[t2].session)
    assert live.tasks(t2) == ["local_bash", "local_agent"]
    chat.used -= live.IDLE_TTL + 1
    live.sweep()
    assert not live.evict("boss") and live.bind("boss", t2, chat.session, "новый конфиг") is chat
    live.Chat("boss", None, None)  # рядом работа — контейнер под новым конфигом не пересоздаётся
    await until(lambda: BUSY[-1])
    chat.used -= live.IDLE_TTL + 1
    proc.tasks()  # кончились: тишина считается заново, claude ещё продолжит
    await until(lambda: not live.tasks(t2))
    live.sweep()
    assert chats()[t2] is chat

    # claude продолжил сам — обычный ход: статус, очередь, итог туда же, черновик убран.
    DONE.clear()
    proc.init()
    proc.q.put_nowait({"type": "stream_event", "event": {"type": "message_start"}})
    await until(lambda: THREADS[t2]["status"] == "running")
    await live.send("boss", "вдогонку", t2, reply_to=5)
    assert live.queued(t2) == ["вдогонку"], live.queued(t2)
    proc.q.put_nowait({"type": "result", "subtype": "success", "result": "дождался"})
    await until(lambda: len(DONE) == 2)
    assert [(d[1]["message"], d[2]) for d in DONE] == [("дождался", None), ("ответ:огонку", 5)], DONE
    assert t2 not in live.DRAFTS

    # «Стоп» без хода — остановить фоновые задачи; нечего останавливать — False.
    proc.tasks("local_bash")
    await until(lambda: live.tasks(t2))
    assert await live.interrupt(t2) and proc.got[-1]["request"] == {"subtype": "stop_task", "task_id": "local_bash"}
    await until(lambda: not live.tasks(t2))
    assert not await live.interrupt(t2)

    # Уснувший разговор — новый процесс с --resume его сессии.
    DONE.clear()
    await live.send("boss", "вернулся", tid)
    await until(lambda: len(DONE) == 1)
    assert PROCS[-1].session == "s1" and "--resume" in PROCS[-1].cmd, PROCS[-1].cmd
    assert DONE[0][1]["message"] == "ответ:рнулся", DONE

    # Памяти контейнера мало — новый процесс усыпляет самый давний простаивающий разговор (t2).
    FREE[0] = 100
    DONE.clear()
    t3 = await live.send("boss", "третий")
    await until(lambda: len(DONE) == 1 and t2 not in chats())
    assert {tid, t3, None} <= set(chats()), chats()
    FREE[0] = 2048

    # Предохранитель MAX_LIVE: лишние простаивающие — в сон, запасной остаётся.
    live.MAX_LIVE = 2
    live.tidy("boss")
    assert len(live.POOL["boss"]) == 2 and None in chats(), chats()
    live.MAX_LIVE = 12

    # Процесс умер посреди хода — ошибка в разговор, процесс из пула.
    DONE.clear()
    await live.send("boss", "умри", t2)
    await until(lambda: len(DONE) == 1)
    assert DONE[0][1]["status"] == "error" and "оборван" in DONE[0][1]["message"], DONE
    assert all(c.tid != t2 for c in live.POOL["boss"])

    # Запасной не поднялся — новому разговору он не достаётся.
    DONE.clear()
    next(c for c in live.POOL["boss"] if c.tid is None).stop()
    DOWN.append("Incus лежит")
    live.tidy("boss")
    await asyncio.sleep(0.01)
    DOWN.clear()
    await live.send("boss", "после сбоя")
    await until(lambda: len(DONE) == 1)
    assert DONE[0][1]["message"] == "ответ:е сбоя", DONE

    # Удалённый разговор — его процесс закрыт.
    live.drop(tid)
    assert all(c.tid != tid for c in live.POOL["boss"])
    print("ok")


asyncio.run(main())
