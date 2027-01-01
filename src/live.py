"""Разговор человека с чат-агентом воркспейса — живые процессы claude, без запуска на сообщение.

Чат-агент — главный (`main`) или ассистент (`resident`). Сообщение человека из панели или
Telegram пишется в stdin процесса `claude --input-format stream-json`; текст ответа идёт в
панель по мере генерации (DRAFTS), итог хода — в разговор и тему, как у прогона (flows.deliver).
DBOS здесь нет: рестарт оркестратора обрывает идущий ответ, человек спросит снова.

Пул на агента без числа слотов: один запасной процесс без сессии для нового разговора и процессы
разговоров, куда пишут. Разговор, молчащий IDLE_TTL, засыпает: процесс закрывается, память
возвращается. Уснувший разговор поднимается через --resume — первый ход около 2 с. Предохранители:
не больше MAX_LIVE процессов на агента, и перед запуском — свободная память контейнера; не хватает —
засыпает самый давний простаивающий. Разговор, где идёт ответ или фоновая
задача, не трогается: закончится задача — claude продолжит сам.
Ходы разговора идут по одному: следующее сообщение уходит в stdin после итога предыдущего, а пока
ждёт — видно в панели (queued). Ход, который claude начал сам после фоновой задачи, — такой же ход.
Остановка (interrupt) обрывает только текущий ход, очередь идёт дальше; хода нет — фоновые задачи.
Прогоны по триггеру и dispatch_agent — во flows, в одноразовом LXC.
"""

import asyncio
import json
import logging
import time

import actions
import agents
import flows
import gateway
import notes
import tg
import threads

log = logging.getLogger("live")
IDLE_TTL = 900  # с тишины в разговоре до сна его процесса
MAX_LIVE = 12  # процессов на агента, с запасным
KEEP_MB = 2048  # память keep-контейнера: процессы разговоров, git и тесты агента
SPARE_MB = 400  # свободной памяти нужно под новый процесс
# Разговор с ключом — задача: в каждом ходе агент называет её состояние; человеку — текст над JSON.
STATE = ('"status": "need_human" | "waiting" | "ok", "title": "что с задачей сейчас: чего ждёт, до 60 знаков", '
         '"due": "срок ГГГГ-ММ-ДД, если он есть"}. '
         'need_human — ждёт человека, waiting — ждёт других, ok — задача закончена.')
TASK = agents.ASK + "{" + STATE
NEW = agents.ASK + '{"key": "короткое имя задачи", "task": "название, 2-4 слова", ' + STATE + (
    ' Это новая задача с доски: JSON заводит её карточку. Передал её агенту через dispatch_agent с key — JSON не нужен, карточка будет у него.')
POOL: dict[str, list["Chat"]] = {}
DRAFTS: dict[int, str] = {}  # разговор → текст ответа, который ещё пишется
HINTS: dict[int, str] = {}  # разговор → вероятная следующая реплика человека, от claude
INC = None  # клиент Incus живых процессов: их websocket'ы держатся на его сессии
LOCKS: dict[str, asyncio.Lock] = {}  # keep-контейнер агента создаётся по одному
_wake: asyncio.Event | None = None
TASKS: set = set()  # ходы, ждущие запуска процесса: без ссылки их снимет сборщик мусора


def is_chat(a: dict) -> bool:
    return a["main"] or a["resident"]


async def changed(timeout: float) -> None:
    """Ждать новый текст в DRAFTS не дольше timeout: панель шлёт его сразу, а не раз в секунду."""
    global _wake
    _wake = _wake or asyncio.Event()
    try:
        await asyncio.wait_for(_wake.wait(), timeout)
    except TimeoutError:
        pass


def notify() -> None:
    global _wake
    if _wake:
        _wake.set()
    _wake = asyncio.Event()


class Chat:
    def __init__(self, agent: str, tid: int | None, session: str | None) -> None:
        self.agent, self.tid, self.session = agent, tid, session
        self.fresh = session is None  # первое сообщение нового разговора — с PROMPT.md, если он есть
        self.turns: list[dict] = []  # ходы по порядку; первый — в работе
        self.last = {"reply_to": None, "quiet": True}  # последний ход человека: ответ claude по своей воле — туда же
        self.tasks: list[dict] = []  # фоновые задачи claude: task_id, task_type
        self.used = time.monotonic()
        self.opts: dict = {}
        self.limits: dict = {}  # с какими запущен: настройки могут сломать посреди хода
        self.sig, self.known, self.proc, self.token, self.timer = "", [], None, "", None
        self.ready = asyncio.ensure_future(self._start())

    @property
    def busy(self) -> bool:
        """Идёт ход или фоновая задача: закончится — claude сам продолжит разговор, усыплять нельзя."""
        return bool(self.turns or self.tasks)

    async def _start(self) -> None:
        global INC
        from incus import Incus
        import resident

        a = agents.load(self.agent)
        self.token = gateway.issue(self.agent, agents.perms_of(a))
        self.sig, self.known, self.limits = signature(a), known(a), a["limits"]
        a["model"] = await agents.latest(a["model"])
        p = agents.plan(a, agents.access(a["access"]), self.token)
        self.opts = {"model": a["model"], "effort": a["effort"]}
        cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--prompt-suggestions", *p["flags"], *(["--resume", self.session] if self.session else [])]
        if a["resident"]:
            self.proc = await resident.spawn(cmd, p["env"], p["cwd"])
        else:
            INC = INC or Incus()
            async with LOCKS.setdefault(self.agent, asyncio.Lock()):
                busy = any(c.busy for c in POOL.get(self.agent, []) if c is not self)
                box = await INC.keep(self.agent, max(KEEP_MB, a["limits"]["memory_mb"]), p["files"], p["disks"], p["network"], p["image"], busy=busy)
            used, total = await INC.memory(box)
            if total - used < SPARE_MB * 2**20:
                evict(self.agent, self)
            self.proc = await INC.spawn(box, cmd, p["env"], p["cwd"])
        asyncio.ensure_future(self._read())

    async def write(self, msg: dict) -> None:
        await self.proc.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())

    async def _read(self) -> None:
        buf = b""
        try:
            async for chunk in self.proc.chunks():
                *lines, buf = (buf + chunk).split(b"\n")
                for line in lines:
                    if line.strip():
                        await self._event(json.loads(line))
        except Exception:
            log.exception("%s: поток процесса", self.agent)
            await self.proc.kill()  # жив, но его больше никто не слушает
        await self._died()

    async def _event(self, e: dict) -> None:
        self.used = time.monotonic()  # тишина считается от последнего события
        if e["type"] == "system" and e.get("subtype") == "init":  # начало каждого хода
            own = not self.turns  # человек не писал: закончилась фоновая задача; повторять при 429 нечего
            if own:
                self.turns.append({**self.last, "stopped": False, "tries": agents.RETRIES, "t": time.monotonic()})
                self._arm()
            self.turns[0]["started"] = True
            HINTS.pop(self.tid, None)
            self.session = e["session_id"]  # панель находит журнал сессии по threads.session
            await threads.save(self.tid, self.agent, 0, self.session, "running")
        elif e["type"] == "system" and e.get("subtype") == "background_tasks_changed":  # всегда полный список
            self.tasks = e["tasks"]
        elif e["type"] == "stream_event" and self.tid:
            ev = e["event"]
            if ev["type"] == "message_start":
                DRAFTS[self.tid] = ""
            elif ev["type"] == "content_block_delta" and ev["delta"].get("type") == "text_delta":
                DRAFTS[self.tid] = DRAFTS.get(self.tid, "") + ev["delta"]["text"]
            else:
                return
            notify()
        elif e["type"] == "result":
            await self._finish(e)
        elif e["type"] == "prompt_suggestion" and self.tid and not self.turns:
            HINTS[self.tid] = e["suggestion"].strip()
        elif e["type"] == "control_response" and e["response"].get("subtype") == "error":
            log.warning("%s: %s", self.agent, e["response"].get("error"))

    async def _finish(self, e: dict) -> None:
        if not self.turns:
            return
        turn = self.turns.pop(0)
        if self.timer:
            self.timer.cancel()
        r = {**agents.outcome(e, self.limits), "session": self.session,
             "actions": gateway.take(self.token)}
        if turn.get("stopped"):
            r.update(status="ok", summary="остановлен", message="⏹ Ход остановлен.")
        elif r.get("limited") and turn.setdefault("tries", 0) < agents.RETRIES:  # 429: тот же ход через минуту
            turn["tries"] += 1
            self.turns.insert(0, turn)  # _died снимет таймер и вернёт ход ошибкой, если разговор остановят
            self.timer = asyncio.get_running_loop().call_later(agents.PAUSE, self._retry, turn)
            return
        log.info("%s: ход %.1f с, %s", self.agent, time.monotonic() - turn["t"], r["status"])
        await self._deliver(r, turn)
        if self.turns:
            await self._send(self.turns[0])
        tidy(self.agent)

    def _retry(self, turn: dict) -> None:
        """Пауза после 429 вышла: ход снова в stdin; остановили во время паузы — итог «остановлен»."""
        if self.turns and self.turns[0] is turn:
            asyncio.ensure_future(self._finish({}) if turn.get("stopped") else self._send(turn))

    async def _deliver(self, r: dict, turn: dict) -> None:
        DRAFTS.pop(self.tid, None)
        notify()
        try:
            await flows.deliver(self.tid, self.agent, r, turn["reply_to"], turn["quiet"])
        except Exception:  # Telegram лёг — итог в панели всё равно есть: журнал сессии
            log.exception("%s: итог хода", self.agent)

    async def _send(self, turn: dict) -> None:
        """Ход в stdin: модель и effort панели — командами процессу, без перезапуска."""
        self.last = turn
        for k, ctl in (("model", lambda v: {"subtype": "set_model", "model": v}),
                       ("effort", lambda v: {"subtype": "apply_flag_settings", "settings": {"effortLevel": v}})):
            if (v := turn["opts"].get(k)) and v != self.opts.get(k):
                await self.write({"type": "control_request", "request_id": f"{k}-{time.monotonic()}", "request": ctl(v)})
                self.opts[k] = v
        self._arm()
        await self.write({"type": "user", "message": {"role": "user", "content": turn["text"]}})

    def _arm(self) -> None:
        """Срок хода: дольше timeout_sec — процесс снимается."""
        self.timer = asyncio.get_running_loop().call_later(self.limits["timeout_sec"], self.stop, True)

    async def _died(self) -> None:
        """Процесс кончился: штатно (stop) или упал — ходы без итога получают ошибку."""
        if self in POOL.get(self.agent, []):
            POOL[self.agent].remove(self)
        gateway.revoke(self.token)
        if self.timer:
            self.timer.cancel()
        for turn in self.turns:
            err = self.proc.err.strip()[-500:] if self.proc else ""
            await self._deliver({"status": "error", "summary": "процесс", "session": self.session, "actions": [],
                                 "message": "Ответ оборван: процесс claude завершился." + (f"\n{err}" if err else "")}, turn)
        self.turns.clear()

    def stop(self, hard: bool = False) -> None:
        """Убрать из пула; штатно — EOF в stdin, процесс допишет и выйдет; hard — по таймауту хода."""
        if self in POOL.get(self.agent, []):
            POOL[self.agent].remove(self)
        if self.proc:
            asyncio.ensure_future(self.proc.kill() if hard else self.proc.close())
        else:  # не поднялся: _read не запущен, токен — здесь
            self.ready.cancel()
            gateway.revoke(self.token)


def signature(a: dict) -> str:
    """Что задано процессу при запуске: поменялось — процесс разговора пересоздаётся с --resume."""
    mds = [agents.root(a["workspace"]) / "CLAUDE.md", a["state"] / "CLAUDE.md"]  # общие и свои инструкции главного
    return json.dumps([a["model"], a["effort"], a["limits"], a["permissions"], a["notes"], a["main"],
                       *(agents.inside(a["workspace"], f).read_text() if f.exists() else "" for f in mds)], sort_keys=True, default=str)


def known(a: dict) -> list[int]:
    """Когда менялись оглавления памяти и заметок: claude читает их при старте, запасной процесс мог прочесть прежние."""
    files = [*a["state"].glob("projects/*/memory/MEMORY.md"), *([notes.ROOT / "INDEX.md"] if a["notes"] else [])]
    return [f.stat().st_mtime_ns for f in files if f.exists()]


async def send(agent: str, text: str, tid: int | None = None, reply_to: int | None = None,
               quiet: bool = False, opts: dict | None = None, task: bool = False) -> int:
    """Сообщение человека чат-агенту; новый разговор (tid None) заводится сразу — панель открывает
    его и смотрит, как пишется ответ. task — новая задача с доски. Возвращает id разговора."""
    a = agents.load(agent)
    t = await threads.get(tid) if tid else None
    if not t:  # тема Telegram, если уже есть; открывается при итоге — flows.topic
        thread = tg.OWNER if a["dm"] else (await threads.topic(agent) or 0)
        tid = await threads.save(None, agent, thread, None, "running")
    session = t and t["session"]
    chat = bind(a, agent, tid, session)
    shown = text
    text = await actions.take_edits(session, text)
    if chat.fresh:
        chat.fresh = False
        if a["prompt"]:  # у главного его нет: инструкции — CLAUDE.md
            text = f"{a['prompt']}\n\nСообщение человека:\n{text}"
    if t and t["key"]:
        text += TASK
    elif task:
        text += NEW
    await threads.save(tid, agent, 0, None, "running")
    turn = {"text": text, "shown": shown, "reply_to": reply_to, "quiet": quiet, "opts": opts or {}, "t": time.monotonic()}
    chat.turns.append(turn)
    tidy(agent)
    start = asyncio.ensure_future(go(chat, turn))  # не ждать запуска: панель открывает разговор сразу
    TASKS.add(start)
    start.add_done_callback(TASKS.discard)
    return tid


async def go(chat: Chat, turn: dict) -> None:
    try:
        await chat.ready
    except BaseException as e:  # и CancelledError: процесс сняли, пока поднимался
        log.exception("%s: процесс не поднялся", chat.agent)
        chat.stop()
        chat.turns.remove(turn)
        await chat._deliver({"status": "error", "summary": "процесс", "session": chat.session, "actions": [],
                             "message": f"Агент не запустился: {type(e).__name__}: {e}"[:1500]}, turn)
        return
    if chat.turns and chat.turns[0] is turn:
        await chat._send(turn)


def chat_of(tid: int) -> Chat | None:
    return next((c for pool in POOL.values() for c in pool if c.tid == tid), None)


def tasks(tid: int) -> list[str]:
    """Типы фоновых задач разговора — для счётчика в панели."""
    return [t["task_type"] for t in c.tasks] if (c := chat_of(tid)) else []


def queued(tid: int) -> list[str]:
    """Сообщения разговора, которые claude ещё не взял, — для полосы очереди в панели."""
    return [t["shown"] for t in c.turns if not t.get("started")] if (c := chat_of(tid)) else []


def starting(tid: int) -> bool:
    """Ход есть, но claude его ещё не взял: поднимается процесс."""
    return bool((c := chat_of(tid)) and c.turns and not c.turns[0].get("started"))


async def interrupt(tid: int) -> bool:
    """Оборвать текущий ход: процесс жив, claude отвечает result, _finish берёт следующий из очереди.
    Хода нет — остановить фоновые задачи."""
    if not (c := chat_of(tid)) or not c.proc:
        return False
    if not c.turns:
        for t in (tasks := c.tasks):  # список сменится, пока пишем
            await c.write({"type": "control_request", "request_id": f"stop-{t['task_id']}",
                           "request": {"subtype": "stop_task", "task_id": t["task_id"]}})
        return bool(tasks)
    if c.turns[0].get("stopped"):
        return False
    c.turns[0]["stopped"] = True
    await c.write({"type": "control_request", "request_id": f"stop-{time.monotonic()}", "request": {"subtype": "interrupt"}})
    return True


def bind(a: dict, agent: str, tid: int, session: str | None) -> Chat:
    pool, sig = POOL.setdefault(agent, []), signature(a)
    for c in [c for c in pool if c.tid is None and (c.sig and (c.sig, c.known) != (sig, known(a)) or c.ready.done() and c.ready.exception())]:
        c.stop()  # запасной со старым конфигом или старыми оглавлениями, или не поднялся
    chat = next((c for c in pool if c.tid == tid), None)
    if chat and chat.sig and chat.sig != sig and not chat.busy:
        chat.stop()  # agent.yaml или CLAUDE.md поменялись: тот же разговор в новом процессе
        chat, session = None, chat.session or session
    if not chat and session is None:
        chat = next((c for c in pool if c.tid is None), None)
    if not chat:
        chat = Chat(agent, tid, session)
        pool.append(chat)
    chat.tid, chat.used = tid, time.monotonic()
    return chat


def tidy(agent: str) -> None:
    """Запасной процесс есть всегда; сверх MAX_LIVE засыпают простаивающие разговоры, давние первыми."""
    pool = POOL.setdefault(agent, [])
    if not any(c.tid is None for c in pool):
        pool.append(Chat(agent, None, None))
    while len(pool) > MAX_LIVE and evict(agent):
        pass


def evict(agent: str, keep: "Chat | None" = None) -> bool:
    """Усыпить самый давний простаивающий разговор агента; False — усыплять нечего."""
    idle = [c for c in POOL.get(agent, []) if c.tid is not None and not c.busy and c is not keep]
    if idle:
        min(idle, key=lambda c: c.used).stop()
    return bool(idle)


def sweep() -> None:
    """Разговоры, молчащие IDLE_TTL, — в сон."""
    now = time.monotonic()
    for pool in list(POOL.values()):
        for c in [c for c in pool if c.tid is not None and not c.busy and now - c.used > IDLE_TTL]:
            c.stop()


async def sweeper() -> None:
    while True:
        await asyncio.sleep(60)
        sweep()


def drop(tid: int) -> None:
    """Разговор удалён: его процесс больше не нужен."""
    for pool in POOL.values():
        for c in [c for c in pool if c.tid == tid and not c.turns]:
            c.stop()


async def interrupted() -> None:
    """Ходы, оборванные рестартом, до DBOS.launch: у чат-агента — ошибка, человек спросит снова; прогон DBOS повторит сама."""
    chat = [n for n, c in agents.configs().items() if is_chat(c)]
    await actions.q("UPDATE threads SET status = CASE WHEN agent = ANY(%s) THEN 'error' ELSE 'ok' END, "
                    "error = 'Прервано перезапуском коробки' WHERE status = 'running'", chat)


async def warm_all() -> None:
    """На старте: запасной процесс каждому чат-агенту, первый разговор — без ожидания."""
    for n, c in agents.configs().items():
        if is_chat(c):
            tidy(n)
    TASKS.add(asyncio.ensure_future(sweeper()))
