"""Прогоны агентов: расписание или ответ человека → очередь → LXC → постоянная тема агента.

Прогоны одного агента идут по одному (раздел очереди на агента): общий `/state` и сессии.
У параллельного (`parallel` в agent.yaml) — своя очередь с этим пределом, раздел в ней — разговор:
разговоры идут одновременно, в каждом ходы по одному. Его preflight — в общей очереди, по одному,
и только раздаёт новости по разговорам ключей (spread). Ответ человека — новый прогон с `--resume` той сессии, на чьё сообщение он ответил, а не
ожидание внутри workflow: ответить можно на любое старое сообщение темы. Сделанные шаги
(прогон, сообщение) при рестарте не повторяются; прерванный прогон DBOS повторит целиком,
его контейнер убирает agents.cleanup() на старте.
"""

import asyncio
import logging
import time
from contextlib import nullcontext
from contextvars import Context
from datetime import UTC, datetime, timedelta

from dbos import DBOS, SetEnqueueOptions, SetWorkflowID

import actions
from adapters import mail
import agents
import schedules
import tg
import threads

log = logging.getLogger("flows")
Q = None  # очередь живёт в базе DBOS: регистрируется после launch, init()
QUEUES: dict = {}  # параллельный агент → его очередь, queues()
# Идущие прогоны для панели, по workflow: agent, stage (check — ищет работу, work — модель, stop, limit — ждёт лимит), since, thread.
NOW: dict[str, dict] = {}
TASKS: dict[str, asyncio.Task] = {}  # их задачи — для stop()
HISTORY = timedelta(days=1)  # законченные запуски DBOS нужны только ей самой, а в них тексты писем и ответов


async def init() -> None:
    global Q
    Q = await DBOS.register_queue_async("agents", partition_concurrency=1)


async def queues() -> None:
    """Очереди параллельных агентов по agent.yaml. Убрали parallel — очередь остаётся в базе и
    дорабатывает своё, новые прогоны идут в общую."""
    global QUEUES
    QUEUES = {n: await DBOS.register_queue_async(f"agents-{n}", global_concurrency=c["parallel"], partition_concurrency=1)
              for n, c in agents.configs().items() if c["parallel"]}


async def enqueue(name: str, prompt: str | None, tid: int | None = None, reply_to: int | None = None,
                  quiet: bool = False, wf_id: str | None = None, sender: str | None = None,
                  opts: dict | None = None, once: bool = False, event: bool = False) -> int | None:
    """sender — имя агента, передавшего задачу через dispatch_agent; None — человек или триггер.
    once — если такой прогон агента уже ждёт или идёт, второй не ставится. event — новость preflight.
    Сообщение параллельному агенту без разговора заводит разговор сразу: он — раздел очереди. Внутри
    workflow tid передавать готовым: запись в базу здесь — не шаг DBOS. Итог — разговор, если он уже есть."""
    q, part = Q, name
    if name in QUEUES and prompt is not None:
        q, tid = QUEUES[name], tid or await threads.save(None, name, 0, None, "ok")
        part = str(tid)
    dedup = {"deduplication_id": name, "duplication_policy": "return-existing"} if once else {}
    with SetEnqueueOptions(queue_partition_key=part, **dedup), SetWorkflowID(wf_id) if wf_id else nullcontext():
        await q.enqueue_async(turn, name, prompt, tid, reply_to, quiet, sender, opts, event)
    return tid


def now(name: str) -> dict | None:
    """Идущий прогон агента для его карточки; у параллельного — самый ранний, остальные видны по разговорам."""
    return min((v for v in NOW.values() if v["agent"] == name), key=lambda v: v["since"], default=None)


async def waiting() -> dict[int, list[str]]:
    """Сообщения фоновым агентам, до которых прогон ещё не дошёл: разговор → тексты, для панели."""
    out, running = {}, {r["id"] for r in await actions.q("SELECT id FROM threads WHERE status = 'running'")}
    names = ["agents", *(q.name for q in QUEUES.values())]
    for w in await DBOS.list_queued_workflows_async(queue_name=names, load_output=False):
        _, text, tid, *_ = w.input["args"]
        if tid and text and (w.status == "ENQUEUED" or tid not in running):  # взят в работу, модель не запущена — ещё ждёт
            out.setdefault(tid, []).append(text)
    return out


def stop(name: str, tid: int | None = None) -> bool:
    """Остановить прогоны агента: контейнер убирает finally в agents._run, курсор preflight остаётся на месте.
    tid — у параллельного агента только прогон этого разговора, у остальных прогон у агента один."""
    hit = [k for k, v in NOW.items() if k in TASKS and v["agent"] == name
           and (tid is None or name not in QUEUES or v["thread"] == tid)]
    for k in hit:
        NOW[k]["stage"] = "stop"
        TASKS.pop(k).cancel()
    return bool(hit)


@DBOS.step()
async def run(name: str, prompt: str | None, session: str | None, sender: str | None = None,
              opts: dict | None = None, tid: int | None = None, event: bool = False) -> dict:
    started, wf = datetime.now(UTC), DBOS.workflow_id
    NOW[wf] = {"agent": name, "stage": "check" if prompt is None else "work", "since": started, "thread": tid}

    async def begin(session: str) -> None:  # разговор — в панели с начала прогона, а не с итога
        nonlocal tid
        tid = await threads.save(tid, name, 0, session, "running")
        NOW[wf] |= {"stage": "work", "thread": tid}

    try:
        if event:
            prompt = f"{agents.NEWS}\n{prompt}"
        if sender:
            prompt = f"Задача от агента {sender}:\n{prompt}"
        if prompt is not None and session is None:  # новый разговор: без PROMPT.md агент без инструкций
            who = "" if sender or event else "Сообщение человека:\n"
            prompt = f"{agents.load(name)['prompt']}\n\n{who}{prompt}"
        TASKS[wf] = asyncio.ensure_future(agents.run(name, prompt, session, opts=opts, begin=begin))
        r = await TASKS[wf]
    except asyncio.CancelledError:
        if wf in TASKS:  # не stop(), а выключение коробки
            raise
        r = {"skipped": True, "stopped": True}
    except Exception as e:  # кривой agent.yaml, Incus, контейнер — та же ошибка хода: тема, панель, журнал
        log.exception("%s: прогон упал", name)
        text = f"Прогон упал: {type(e).__name__}: {e}"[:1500]
        r = {"status": "error", "summary": text[:200], "message": text, "session": session, "actions": []}
    finally:
        NOW.pop(wf), TASKS.pop(wf, None)
    return {**r, "started": started, "tid": tid}


@DBOS.step()
async def topic(name: str) -> int:
    """Тема агента в Telegram; 0 — темы нет и открыть не дали."""
    if not tg.bot:
        return 0
    try:
        dm = agents.load(name)["dm"]
    except Exception:  # agent.yaml сломан: тема из базы, ошибка хода дойдёт до неё
        dm = False
    if dm or not tg.chat_of(name):
        return tg.OWNER  # ассистент и агенты без группы — в личке, «тема» = чат владельца
    if (t := await threads.topic(name)) is None:
        try:
            t = await tg.open_topic(name)
        except Exception as e:  # нет прав на темы: разговор живёт в панели, тема — со следующего хода
            log.warning("%s: тема не открылась: %s", name, e)
            return 0
        await threads.set_topic(name, t)
    return t


@DBOS.step()
async def get_session(tid: int) -> str | None:
    return (await threads.get(tid) or {}).get("session")


@DBOS.step()
async def save(tid: int | None, name: str, thread: int, session: str | None, status: str,
               error: str | None = None, key: str | None = None, note: str | None = None, title: str | None = None,
               due: str | None = None) -> int:
    return await threads.save(tid, name, thread, session, status, error, key, note, title, due)


@DBOS.step()
async def by_key(name: str, key: str) -> int | None:
    return await threads.by_key(name, key)


@DBOS.step()
async def post(tid: int, name: str, thread: int, text: str, reply_to: int | None) -> None:
    await threads.add_msgs(tid, await tg.post(name, thread, text, reply_to))


@DBOS.step()
async def cards(tid: int, name: str, thread: int, r: dict) -> None:
    """Карточки предложенных за прогон действий — в Telegram всегда, и из панели тоже."""
    for row in await actions.attach(r.get("actions") or [], thread, r.get("session")):
        if not thread:
            continue  # темы нет — карточка только в панели
        mid = await tg.card(name, thread, row)
        await actions.q("UPDATE pending_actions SET message_id = %s WHERE id = %s", mid, row["id"])
        await threads.add_msgs(tid, [mid])


@DBOS.step()
async def take_edits(session: str | None, text: str) -> str:
    return await actions.take_edits(session, text)


@DBOS.step()
async def record(name: str, started: datetime | None, status: str, text: str, thread: int | None = None,
                 tags: list[str] | None = None) -> None:
    await schedules.add(name, started, status, text, thread, tags)


@DBOS.workflow()
async def scheduled(when: datetime, name: str) -> None:
    if agents.index().get(name) == name:
        await review(name)
    else:
        await enqueue(name, None, once=True)


@DBOS.step()
async def review(name: str) -> None:
    import daily  # он сам импортирует flows через live

    # Пустой контекст: поднятый здесь процесс разговора живёт дольше workflow, его шаги — не шаги этого workflow.
    await asyncio.create_task(daily.review(name), context=Context())


@DBOS.workflow()
async def turn(name: str, prompt: str | None, tid: int | None, reply_to: int | None, quiet: bool,
               sender: str | None = None, opts: dict | None = None, event: bool = False) -> None:
    """prompt None — прогон по триггеру, новый разговор; иначе ответ человека в разговор tid.
    quiet — ответ из панели: человек читает его там, в тему уходят только карточки.
    event — новость preflight параллельного агента в разговор её ключа."""
    session = None
    if tid:
        session = await get_session(tid)
        if not event:
            prompt = await take_edits(session, prompt)
    trig = f"agent-{name}" if prompt is None or event else None  # прогон по триггеру — в журнал расписания
    for _ in range(agents.RETRIES):
        r = await run(name, prompt, session, sender, opts, tid, event)
        tid = r["tid"]
        if not (r.get("closed") or r.get("limited")):
            break
        # Лимит: ни preflight, ни модели — курсор стоит. Ждём в этом же workflow: сон DBOS переживает
        # рестарт, следующие прогоны агента ждут в очереди за ним. Исчерпали попытки — ошибка как есть.
        log.info("%s: лимит, повтор через %s с", name, agents.PAUSE)
        if trig and r.get("closed"):
            await record(trig, r["started"], "skipped", f"лимит исчерпан: {r['closed']}"[:300])
        NOW[DBOS.workflow_id] = {"agent": name, "stage": "limit", "since": r["started"], "thread": tid}
        await DBOS.sleep_async(r.get("retry") or agents.PAUSE)
        NOW.pop(DBOS.workflow_id)
    if "events" in r:
        await spread(name, r["events"])
        await record(trig, r["started"], "skipped", "preflight → " + ", ".join(k or "новый разговор" for k in r["events"]))
        return
    if r.get("skipped"):
        if tid:  # остановлен или начинали до лимита, а после паузы работы уже нет
            await save(tid, name, 0, None, "ok")
        if r.get("stopped"):
            log.info("%s: остановлен человеком", name)
            if trig:
                await record(trig, r["started"], "ok", "остановлен человеком", tid, ["остановлен"])
            return
        log.info("%s: preflight — работы нет, код %s %s", name, r["rc"], r["err"])
        if trig:
            await record(trig, r["started"], "skipped" if r["rc"] == 0 else "error",
                         "preflight: работы нет" if r["rc"] == 0 else f"preflight, код {r['rc']}: {r['err'][-300:]}")
        return
    log.info("%s: %s %s", name, r["status"], r["summary"])
    tid = await deliver(tid, name, r, reply_to, quiet)
    if trig:
        await record(trig, r["started"], r["status"], r.get("summary") or (r.get("message") or "")[:200], tid,
                     r.get("tags"))


async def of_key(name: str, key: str) -> int:
    """Разговор задачи; нет его — новый с этим ключом."""
    return await by_key(name, key) or await save(None, name, 0, None, "ok", None, key)


async def spread(name: str, events: dict[str, str]) -> None:
    """Новости preflight параллельного агента — каждая в разговор своего ключа, ключ без разговора и "" — в новый."""
    for key, text in events.items():
        tid = await (of_key(name, key) if key else save(None, name, 0, None, "ok"))
        await enqueue(name, text, tid, event=True)


async def deliver(tid: int | None, name: str, r: dict, reply_to: int | None, quiet: bool) -> int:
    """Итог — в разговор, тему и карточки: и прогона (turn), и хода живого процесса (live.py) — вне workflow шаги
    DBOS работают как обычные функции. key итога закрепляет за разговором его задачу."""
    thread = await topic(name)
    tid = await save(tid, name, thread, r["session"], r["status"], r["message"] if r["status"] == "error" else None,
                     r.get("key"), r.get("title"), r.get("task"), r.get("due"))
    if r["message"] and not quiet and thread:
        await post(tid, name, thread, r["message"], reply_to)
    await cards(tid, name, thread, r)
    return tid


WATCHERS = []  # ссылки на задачи: без них сборщик мусора их снимет
MAIL: dict[tuple[str, mail.Box], asyncio.Task] = {}  # опрос ящиков: агент и ящик → задача


async def reload() -> None:
    """Настройки агентов и ключи с диска — в очереди, расписания и опрос почты: на старте и после правки."""
    await queues()
    schedule_all()
    await watch_all()


async def watch_all() -> None:
    """trigger.mail: опрос ящиков и прогон при подключении ящика, в том числе на старте — письма, пришедшие,
    пока коробка лежала. Нового нет — прогон кончится на preflight, без модели."""
    want = {(n, mail.mine(n, acc)) for n, c in agents.configs().items() for acc in c["mail"]}
    for k in MAIL.keys() - want:
        MAIL.pop(k).cancel()
    new = want - MAIL.keys()
    for n, box in new:
        MAIL[n, box] = asyncio.create_task(mail.watch(box, lambda n=n: wake(n)))
    for n in {n for n, _ in new}:
        await wake(n)


async def wake(name: str) -> None:
    """Новое письмо: прогон, если триггер не на паузе. Письма за паузу не теряются — курсор
    preflight стоит, «Включить» в панели сразу запускает прогон."""
    if not await schedules.paused(name):
        await enqueue(name, None)


@DBOS.workflow()
async def purge(when: datetime, _: None) -> None:
    await purge_step()


@DBOS.step()
async def purge_step() -> None:
    started = datetime.now(UTC)
    try:
        text = await purge_work()
    except Exception as e:
        await schedules.add("purge", started, "error", f"{type(e).__name__}: {e}"[-300:])
        raise
    await schedules.add("purge", started, "ok", text)


async def purge_work() -> str:
    """Ночная очистка: разговоры без движения дольше retention_days агента, кроме архива, ждущих человека
    или других (need_human, waiting) и с нерешёнными действиями; тем же сроком файлы сессий, у которых разговора нет;
    затем история DBOS, журнал расписаний и снимки браузера старше недели."""
    days = {n: c["retention_days"] for n, c in agents.configs().items()}
    gone = []
    for r in await actions.q("SELECT DISTINCT agent FROM threads"):  # и агенты, чьей папки уже нет
        gone += await threads.delete("agent = %s AND NOT archived AND status NOT IN ('need_human', 'waiting') AND updated_at < now() - %s * interval '1 day'",
                                     r["agent"], days.get(r["agent"], agents.RETENTION))
    for r in gone:
        agents.forget(r["agent"], r["session"])
    known = {r["session"] for r in await actions.q("SELECT session FROM threads")}
    lost = [(n, s) for n, d in days.items() for s in agents.stale(n, d) - known]
    for n, s in lost:
        agents.forget(n, s)
    old = await DBOS.list_workflows_async(end_time=(datetime.now(UTC) - HISTORY).isoformat(), load_input=False,
                                          load_output=False, status=["SUCCESS", "ERROR", "CANCELLED"])
    await DBOS.delete_workflows_async([w.workflow_id for w in old])
    await actions.q("DELETE FROM runs WHERE started < now() - interval '31 days'")  # на журнале — сводка в карточке агента
    shots = [f for f in agents.WS.resolve().glob("*/workspace/.playwright-mcp/*")  # папку пишет агент: ссылки пропускаем
             if f.resolve() == f and f.is_file() and f.stat().st_mtime < time.time() - 7 * 86400]
    for f in shots:
        f.unlink()
    text = (f"удалено: разговоров {len(gone)}, сессий без разговора {len(lost)}, запусков {len(old)}, снимков браузера {len(shots)}"
            if gone or lost or old or shots else "удалять было нечего")
    log.info("очистка: %s", text)
    return text


async def rescan(every: int = 60) -> None:
    """Главный агент правит agent.yaml, а человек — workspace.yaml и keys.env прямо на диске: раз в минуту,
    если поменялись, перечитываются. Кривой агент выпадет из configs() с ошибкой в логе и в панели."""
    seen = None
    while True:
        try:
            sig = sorted((str(f), f.stat().st_mtime)
                         for g in ("*/workspace.yaml", "*/keys.env", "*/workspace/staff/agents/*/agent.yaml")
                         for f in agents.WS.glob(g))
        except FileNotFoundError:  # файл удалили между glob и stat — посмотрим через минуту
            sig = seen
        if seen is not None and sig != seen:
            try:
                await reload()
            except Exception:
                log.exception("перечитывание агентов")
        seen = sig
        await asyncio.sleep(every)


async def bases() -> None:
    """Раз в минуту: поменялся setup.sh воркспейса или agent-base — собрать заготовку его контейнеров.
    Упавший скрипт ждёт правки файла."""
    from incus import Incus

    inc, failed = Incus(), {}
    while True:
        for ws in agents.workspaces():
            try:
                f = agents.root(ws) / "setup.sh"
                at = f.stat().st_mtime if f.is_file() else None
                if at and failed.get(ws) == at:
                    continue
                if err := await inc.base(ws, agents.text(ws, f).encode() if at else None, agents.workspace(ws)["network"]):
                    failed[ws] = at
                    log.warning("%s: setup.sh: %s", ws, err)
                    await tg.post(ws, await topic(ws), f"setup.sh упал, агенты работают на прежнем окружении:\n```\n{err}\n```")
            except Exception:
                log.exception("%s: заготовка", ws)
        await asyncio.sleep(60)


def schedule_all() -> None:
    """Расписания из `agent.yaml` — в базу DBOS. apply_schedules только добавляет и меняет:
    расписание агента без cron или без agent.yaml удаляется здесь."""
    cfgs = agents.configs()
    want = [{"schedule_name": f"agent-{n}", "workflow_fn": scheduled,
             "schedule": cfg["cron"], "context": n, "cron_timezone": agents.TZ}
            for n, cfg in cfgs.items() if cfg["cron"]]
    want.append({"schedule_name": "purge", "workflow_fn": purge, "schedule": "0 4 * * *", "context": None,
                 "cron_timezone": agents.TZ})
    DBOS.apply_schedules(want)
    # Агент с кривым agent.yaml расписание и паузу сохраняет: главный мог сохранить полфайла.
    broken = {f.parent.name for f in agents.WS.glob("*/workspace/staff/agents/*/agent.yaml")} - set(cfgs)
    keep = {w["schedule_name"] for w in want} | {f"agent-{n}" for n in broken}
    for s in DBOS.list_schedules(schedule_name_prefix="agent-"):
        if s["schedule_name"] not in keep:
            DBOS.delete_schedule(s["schedule_name"])
