"""Настоящая коробка для тестов: main.py, Postgres, файлы и процессы — свои, подменена только сеть.

Подмена — серверы на localhost: Telegram Bot API, REST API Incus, модель. Команды «контейнера» фейковый Incus
исполняет по-настоящему, с дисками из запроса, в отдельном mount namespace. Вместо программы claude — CLAUDE:
спрашивает ответ у модели, то есть у функции теста `box.model`, и ведёт журнал сессии.
Импортировать раньше модулей src: адреса они читают при импорте. Запуск — tests/run.sh.
"""

import asyncio
import inspect
import itertools
import json
import os
import shutil
import signal
import ssl
import subprocess
import tempfile
import traceback
import uuid
from pathlib import Path

import aiohttp
import psycopg
from aiogram.client.telegram import PRODUCTION
from aiohttp import web

TMP = Path(tempfile.mkdtemp())
WS, NOTES = TMP / "workspaces", TMP / "personal"
WS.mkdir()
NOTES.mkdir()
OWNER, GROUP = 1000000001, -100500
NET, INCUS, PANEL, GATEWAY = (f"http://127.0.0.1:{p}" for p in (8001, 8002, 8003, 8446))
PG = os.environ["DATABASE_URL"]  # сервер Postgres: у каждого теста на нём своя база
DB = f"t{uuid.uuid4().hex[:8]}"
with psycopg.connect(PG, autocommit=True) as c:
    c.execute(f"CREATE DATABASE {DB}")
os.environ |= {
    "DATABASE_URL": PG.rsplit("/", 1)[0] + "/" + DB, "WORKSPACES_DIR": str(WS), "HOST_DATA_ROOT": str(TMP), "WEB_PORT": "8003",
    "PERSONAL_DIR": str(NOTES),
    "ANTHROPIC_BASE_URL": NET, "ANTHROPIC_API_KEY": "key", "TG_BOT_TOKEN": "1:tg", "TG_CHAT_ID": str(GROUP),
    "TG_ALLOWED_USER_ID": str(OWNER), "INCUS_URL": INCUS.replace("http", "https"), "INCUS_CERTS": str(TMP), "INCUS_GATEWAY": "127.0.0.1",
    "PAPERLESS_URL": NET + "/paperless", "TELEGRAM_URL": NET + "/telegram", "WHISPER_URL": NET + "/whisper", "WHISPER_API_KEY": "w"}
for k, v in (("base", f"{NET}/bot{{token}}/{{method}}"), ("file", f"{NET}/file/{{path}}")):
    object.__setattr__(PRODUCTION, k, v)
HOSTS = ("api.pachca.com", "www.google.com",  # адреса, зашитые в код: ведут на сервер NET, но по https
         "imap.gmail.com", "smtp.gmail.com", "mail.acme.dev", "smtp.acme.dev")  # почта — серверы в test_mail
subprocess.run("openssl req -x509 -newkey rsa:2048 -nodes -keyout client.key -out client.crt -subj /CN=test -days 2 -addext "
               f"keyUsage=digitalSignature,keyCertSign -addext subjectAltName={','.join('DNS:' + h for h in HOSTS)} 2>/dev/null "
               f"&& cp client.crt server.crt && echo 127.0.0.1 {' '.join(HOSTS)} >>/etc/hosts", shell=True, check=True, cwd=TMP)
os.environ["SSL_CERT_FILE"] = str(TMP / "server.crt")

CLAUDE = '''#!/usr/bin/env python3
import datetime, json, os, pathlib, sys, threading, time, urllib.request, uuid

def arg(k):
    return sys.argv[sys.argv.index(k) + 1] if k in sys.argv else None

old = arg("--resume")
sid = old or arg("--session-id") or str(uuid.uuid4())
log = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"], "projects", os.getcwd().replace("/", "-"), sid + ".jsonl")
if old and not log.exists():
    sys.exit(f"No conversation found with session ID: {old}")
live, out, turn, tasks = "stream-json" in sys.argv, threading.Lock(), 0, []

def say(e):
    with out:
        print(json.dumps(e), flush=True)

def journal(role, content):
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as f:
        f.write(json.dumps({"type": role, "uuid": str(uuid.uuid4()), "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
                            "message": {"role": role, "content": content}}) + "\\n")

def api(text):
    body = json.dumps({"text": text, "argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "session": sid, "pid": os.getpid()})
    r = json.load(urllib.request.urlopen(urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/turn", body.encode())))
    if "die" in r:
        print(r["die"], file=sys.stderr, flush=True)
        os._exit(1)
    return r

def ask(text):
    journal("user", text)
    r = api(text)
    if r.get("result"):
        journal("assistant", [{"type": "text", "text": r["result"]}])
    return {"type": "result", "subtype": "success", "is_error": False, "session_id": sid, **r}

def report(kinds):
    global tasks
    tasks = kinds
    say({"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": k, "task_type": k} for k in kinds]})

def go(text, n):
    global turn
    say({"type": "system", "subtype": "init", "session_id": sid})
    r = ask(text)
    if n != turn:
        return  # ход прервали
    say({"type": "stream_event", "event": {"type": "message_start"}})
    say({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": r.get("result", "")}}})
    time.sleep(r.pop("pause", 0))
    hint, kinds = r.pop("hint", None), r.pop("tasks", [])
    if kinds:
        report(kinds)
    say(r)
    if hint:
        say({"type": "prompt_suggestion", "suggestion": hint})
    if kinds:
        api("фоновая задача")  # тест отвечает, когда она закончилась
        if tasks:  # не остановили — claude продолжает разговор сам
            report([])
            turn += 1
            go("задача закончилась", turn)

if not live:
    print(json.dumps(ask(sys.stdin.read())))
for line in sys.stdin if live else ():
    m = json.loads(line)
    if m["type"] == "user":
        turn += 1
        threading.Thread(target=go, args=(m["message"]["content"], turn), daemon=True).start()
    elif m["request"]["subtype"] == "interrupt":
        turn += 1
        time.sleep(0.3)  # настоящий обрывает не мгновенно: второе «стоп» успевает прийти в тот же ход
        say({"type": "result", "subtype": "error_during_execution", "is_error": True, "session_id": sid})
    elif m["request"]["subtype"] == "stop_task":
        report([t for t in tasks if t != m["request"]["task_id"]])
    else:
        api("control " + json.dumps(m["request"]))
'''
BIN = TMP / "bin"  # в PATH только у «контейнеров»: claude рядом с оркестратором значит resident
BIN.mkdir()
(BIN / "claude").write_text(CLAUDE)
(BIN / "claude").chmod(0o755)


def write(path: str, text: str) -> Path:
    f = WS / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    return f


def agent(ws: str, name: str, cfg: str = "", prompt: str = "Инструкция", preflight: str = "") -> Path:
    d = f"{ws}/workspace/staff/agents/{name}"
    write(f"{d}/PROMPT.md", prompt)
    if preflight:
        write(f"{d}/preflight.py", preflight)
    return write(f"{d}/agent.yaml", cfg or "model: haiku").parent


# --- модель

def model(req: dict):
    """Ответ модели: текст или поля события result, тест ставит свою. req — text, argv, env, cwd, session, pid.
    Ещё в ответе: die — claude умер с этим stderr, pause — секунд от черновика до итога, tasks — фоновые задачи, hint."""
    return "ответ"


LIMITS: dict = {}  # заголовки anthropic-ratelimit-unified-* ответа /v1/messages
MODELS = ["claude-opus-9-1", "claude-opus-9", "claude-haiku-9"]  # каталог; пусто — сервер отвечает ошибкой
STATS: dict = {}  # ответ /stats пула
NAMING = {"asked": [], "name": "Разговор"}  # просьбы назвать разговор и ответ на них; пусто — сервер отвечает ошибкой


async def _turn(r: web.Request) -> web.Response:
    d = model(await r.json())
    d = await d if inspect.isawaitable(d) else d
    return web.json_response(d if isinstance(d, dict) else {"result": d})


async def _messages(r: web.Request) -> web.Response:
    if (q := (await r.json())["messages"][0]["content"]).startswith("Назови разговор"):
        NAMING["asked"].append(q)
        return web.json_response({"content": [{"type": "text", "text": NAMING["name"]}]}, status=200 if NAMING["name"] else 500)
    return web.json_response({}, headers={f"anthropic-ratelimit-unified-{k}": str(v) for k, v in LIMITS.items()})


async def _models(r: web.Request) -> web.Response:
    return web.json_response({"data": [{"id": m} for m in MODELS]}, status=200 if MODELS else 500)


# --- Telegram Bot API

CALLS: list[dict] = []  # всё, что бот вызвал: method и поля
FILES: dict[str, bytes] = {}  # file_id → содержимое
REFUSE: dict[str, object] = {}  # метод Telegram или "incus" → fn(поля): текст отказа или None
_updates: asyncio.Queue = asyncio.Queue()
_ids = itertools.count(100)


async def _tg(r: web.Request) -> web.Response:
    method, d = r.match_info["method"], {k: (v.filename, v.file.read()) if hasattr(v, "file") else v
                                          for k, v in (await r.post()).items()}
    if method == "getUpdates":
        try:
            return web.json_response({"ok": True, "result": [await asyncio.wait_for(_updates.get(), 20)]})
        except TimeoutError:
            return web.json_response({"ok": True, "result": []})
    if why := method in REFUSE and REFUSE[method](d):
        return web.json_response({"ok": False, "error_code": 400, "description": f"Bad Request: {why}"}, status=400)
    n = next(_ids)
    CALLS.append({"method": method, "id": int(d.get("message_id") or n), **d})
    msg = {"message_id": n, "date": 0, "chat": {"id": int(d.get("chat_id", 0)), "type": "supergroup"}, "text": d.get("text")}
    return web.json_response({"ok": True, "result": {
        "getMe": {"id": 1, "is_bot": True, "first_name": "b", "username": "b"}, "sendMessage": msg, "sendDocument": msg, "editMessageText": msg,
        "editMessageReplyMarkup": msg, "createForumTopic": {"message_thread_id": n, "name": "t", "icon_color": 0},
        "getFile": {"file_id": d.get("file_id"), "file_unique_id": "u", "file_path": d.get("file_id")}}.get(method, True)})


async def _file(r: web.Request) -> web.Response:
    return web.Response(body=FILES[r.match_info["id"]])


def said(chat: int | None = None) -> list[dict]:
    """Сообщения бота, старые первыми."""
    return [c for c in CALLS if c["method"] == "sendMessage" and chat in (None, int(c["chat_id"]))]


def user(uid: int) -> dict:
    return {"id": uid, "is_bot": False, "first_name": "u"}


def tell(text: str | None, chat: int = OWNER, thread: int | None = None, reply: int | None = None, uid: int = OWNER, **kw) -> int:
    """Сообщение человека боту; reply — номер сообщения, на которое ответили."""
    n = next(_ids)
    m = {"message_id": n, "date": 0, "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"}, "from": user(uid), "text": text, **kw}
    if thread:
        m["message_thread_id"] = thread
    if reply:
        m["reply_to_message"] = {"message_id": reply, "date": 0, "chat": m["chat"]}
    if text and text.startswith("/"):
        m["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    _updates.put_nowait({"update_id": n, "message": {k: v for k, v in m.items() if v is not None}})
    return n


def press(card: dict, verdict: str, uid: int = OWNER) -> None:
    """Кнопка карточки, которую бот прислал."""
    data = next(b["callback_data"] for row in json.loads(card["reply_markup"])["inline_keyboard"] for b in row if verdict in b["callback_data"])
    _updates.put_nowait({"update_id": next(_ids), "callback_query": {
        "id": "1", "chat_instance": "1", "from": user(uid), "data": data, "message": {
            "message_id": card["id"], "date": 0, "chat": {"id": int(card["chat_id"]), "type": "supergroup"}, "text": card["text"]}}})


# --- Incus

BOXES: dict[str, dict] = {}  # контейнеры: status, config, devices, ephemeral, procs
MADE: list[dict] = []  # запросы на создание
MEMORY = [0, 8 * 2**30]  # занято и лимит, байты
IMAGE = {"id": "v1"}  # отпечаток образа agent-base
_ops: dict[str, dict] = {}

ENTER = 'while [ "$1" != -- ]; do mkdir -p "$(dirname "$3")"; [ -d "$2" ] && mkdir -p "$3" || touch "$3"; ' \
        'mount --bind -o "$1" "$2" "$3" || exit 99; shift 3; done; shift; cd "$1" && shift && exec "$@"'


def _ok(md=None, op: str = "") -> web.Response:
    return web.json_response({"type": "async" if op else "sync", "metadata": md, "operation": op and f"/1.0/operations/{op}"})


def _err(text: str) -> web.Response:
    return web.json_response({"type": "error", "error": text})


def _op(work) -> str:
    oid = uuid.uuid4().hex
    _ops[oid] = {"task": asyncio.ensure_future(work)}
    return oid


async def _nothing(md=None):
    return md


async def _launch(name: str, d: dict, **pipes) -> asyncio.subprocess.Process:
    b, root = BOXES[name], TMP / "rootfs" / name
    binds = [(a, str(p), f"/{p.relative_to(root)}") for a, p in [("rw", root / "root"), *(("rw", f) for f in root.rglob("*") if f.is_file())]]
    binds += [("ro" if v.get("readonly") == "true" else "rw", v["source"], v["path"]) for v in b["devices"].values() if v["type"] == "disk"]
    binds.sort(key=lambda x: x[2].count("/"))
    env = {"PATH": os.environ["PATH"], **d["environment"]}
    p = await asyncio.create_subprocess_exec("unshare", "-m", "sh", "-c", ENTER, "sh", *itertools.chain(*binds), "--", d["cwd"], *d["command"],
                                             env={**env, "PATH": f"{BIN}:{env['PATH']}"}, start_new_session=True, **pipes)
    b["procs"].append(p)
    return p


def _halt(name: str) -> None:
    for p in BOXES[name]["procs"]:
        if p.returncode is None:
            os.killpg(p.pid, signal.SIGKILL)
    BOXES[name]["procs"].clear()


async def _exec(name: str, d: dict) -> dict:
    p = await _launch(name, d, stdout=-1, stderr=-1)
    out = {}
    for fd, data in zip("12", await p.communicate()):
        f = TMP / uuid.uuid4().hex
        f.write_bytes(data)
        out[fd] = f"/logs/{f.name}"
    return {"return": p.returncode, "output": out}


async def _incus(r: web.Request) -> web.StreamResponse:
    parts, body = r.path.strip("/").split("/")[1:], await r.read()
    if why := "incus" in REFUSE and REFUSE["incus"](parts):
        return _err(why)
    match r.method, *parts:
        case "GET", "instances":
            return _ok([f"/1.0/instances/{n}" for n in BOXES])
        case "POST", "instances":
            d = json.loads(body)
            if d["name"] in BOXES:
                return _err("Instance already exists")
            MADE.append(d)
            root = TMP / "rootfs" / d["name"]
            shutil.rmtree(root, ignore_errors=True)
            if d["source"]["type"] == "copy":
                shutil.copytree(TMP / "rootfs" / d["source"]["source"], root)
            (root / "root").mkdir(parents=True, exist_ok=True)
            BOXES[d["name"]] = {**d, "status": "Stopped", "procs": []}
            return _ok(op=_op(_nothing()))
        case "GET", "images", "aliases", _:
            return _ok({"target": IMAGE["id"]})
        case "GET", "operations", oid, "wait":
            if not (task := _ops[oid]["task"]) in (await asyncio.wait([task], timeout=float(r.query.get("timeout", 3600))))[0]:
                return _err("context deadline exceeded")
            return _ok({"status": "Success", "metadata": task.result()})
        case "GET", "operations", oid, "websocket":
            return await _socket(r, _ops[oid], r.query["secret"])
        case _, "instances", name, *_ if name not in BOXES:
            return _err("Instance not found")
        case "GET", "instances", name:
            return _ok({k: BOXES[name][k] for k in ("status", "config")})
        case "GET", "instances", name, "state":
            return _ok({"network": {"eth0": {"addresses": [{"family": "inet"}]}}, "memory": {"usage": MEMORY[0], "total": MEMORY[1]}})
        case "PUT", "instances", name, "state":
            if json.loads(body)["action"] == "start":
                if gone := [d["source"] for d in BOXES[name]["devices"].values() if d["type"] == "disk" and not os.path.exists(d["source"])]:
                    return _err(f"Missing source path {gone[0]!r}")
                BOXES[name]["status"] = "Running"
            else:
                _halt(name)
                BOXES[name]["status"] = "Stopped"
                if BOXES[name]["ephemeral"]:
                    del BOXES[name]
            return _ok(op=_op(_nothing()))
        case "DELETE", "instances", name:
            if BOXES[name]["status"] == "Running":
                return _err("Instance is running")
            del BOXES[name]
            return _ok(op=_op(_nothing()))
        case "POST", "instances", name:  # переименование
            new = json.loads(body)["name"]
            BOXES[new] = BOXES.pop(name)
            shutil.rmtree(TMP / "rootfs" / new, ignore_errors=True)
            (TMP / "rootfs" / name).rename(TMP / "rootfs" / new)
            return _ok(op=_op(_nothing()))
        case "POST", "instances", name, "files":
            f = TMP / "rootfs" / name / r.query["path"].lstrip("/")
            if r.headers["X-Incus-type"] == "directory":
                f.mkdir(exist_ok=True)
            else:
                f.write_bytes(body)
            return _ok()
        case "POST", "instances", name, "exec":
            d = json.loads(body)
            if any(len(a.encode()) > 128 * 1024 for a in d["command"]):
                return _err("argument list too long")  # предел ядра на одну строку argv
            if not d["wait-for-websocket"]:
                return _ok(op=_op(_exec(name, d)))
            p = await _launch(name, d, stdin=-1, stdout=-1, stderr=-1)
            oid = uuid.uuid4().hex
            _ops[oid] = {"proc": p}
            return _ok({"id": oid, "metadata": {"fds": {k: k for k in ("0", "1", "2", "control")}}}, oid)
    raise web.HTTPNotFound


async def _socket(r: web.Request, op: dict, fd: str) -> web.WebSocketResponse:
    ws, p = web.WebSocketResponse(max_msg_size=0), op["proc"]
    await ws.prepare(r)
    if fd in "12":
        src = p.stdout if fd == "1" else p.stderr
        while chunk := await src.read(65536):
            await ws.send_bytes(chunk)
        await ws.send_str("")
        await ws.close()
        return ws
    async for m in ws:
        if fd == "0":
            p.stdin.write(m.data)
        elif p.returncode is None:
            os.killpg(p.pid, m.json()["signal"])
    if fd == "0":
        p.stdin.close()
    return ws


async def _log(r: web.Request) -> web.Response:
    return web.Response(body=(TMP / r.match_info["f"]).read_bytes())


# --- запуск

routes: list = []  # серверы самого теста: web.get("/paperless/…", fn)


async def _serve(port: int, *rs, tls: ssl.SSLContext | None = None) -> None:
    app = web.Application(client_max_size=2**30)
    app.add_routes(rs)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=0)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port, ssl_context=tls).start()


async def network() -> None:
    """Только сеть — тесту, которому не нужна вся коробка."""
    every = (web.post("/turn", _turn), web.post("/v1/messages", _messages), web.get("/v1/models", _models),
             web.get("/stats", lambda r: reply(STATS)), web.post("/bot1:tg/{method}", _tg), web.get("/file/{id}", _file), *routes)
    await _serve(8001, *every)
    await _serve(443, *every, tls=_tls())
    tls = _tls()
    tls.verify_mode = ssl.CERT_REQUIRED  # Incus узнаёт коробку по сертификату
    await _serve(8002, web.get("/logs/{f}", _log), web.route("*", "/{p:.*}", _incus), tls=tls)


def _tls() -> ssl.SSLContext:
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(TMP / "server.crt"))
    ctx.load_cert_chain(TMP / "server.crt", TMP / "client.key")
    return ctx


async def reply(d) -> web.Response:
    return web.json_response(d)


async def start() -> None:
    """Вся коробка: main.main() с опросом Telegram, панелью и Gateway."""
    import main

    await network()
    task = asyncio.ensure_future(main.main())
    await until(lambda: task.done() or any(c["method"] == "getMe" for c in CALLS))
    if task.done():
        task.result()


async def until(what, sec: float = 20):
    """Дождаться правды от what() — обычной или async — и вернуть её."""
    for _ in range(int(sec / 0.05)):
        v = what()
        if v := (await v if inspect.isawaitable(v) else v):
            return v
        await asyncio.sleep(0.05)
    raise AssertionError(f"не дождались: {inspect.getsource(what).strip()}")


async def idle() -> None:
    """Очередь прогонов пуста, ничего не идёт."""
    import flows

    async def quiet():
        return not flows.NOW and not await flows.DBOS.list_queued_workflows_async(
            queue_name=["agents", *(q.name for q in flows.QUEUES.values())])
    await until(quiet)


async def api(method: str, path: str, status: int = 200, **kw):
    """Запрос к панели, как из браузера."""
    async with aiohttp.ClientSession() as s, s.request(method, PANEL + path, **kw) as r:
        body = await r.text()
        assert r.status == status, (method, path, r.status, body[:500])
        return json.loads(body) if "json" in r.content_type else body


class Tab:
    """Вкладка панели с открытым разговором: list, meta, draft — последнее присланное, feed — лента, drafts — все черновики."""

    def __init__(self, tid: int = 0) -> None:
        self.list, self.meta, self.draft, self.drafts, self.feed = {}, {}, "", [], []
        self.task = asyncio.ensure_future(self._read(tid))

    async def _read(self, tid: int) -> None:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None), read_bufsize=2**24) as s, s.get(
                f"{PANEL}/api/stream?thread={tid}") as r:
            async for line in r.content:
                if line.startswith(b"event: "):
                    event = line[7:].decode().strip()
                elif line.startswith(b"data: "):
                    d = json.loads(line[6:])
                    if event in ("reset", "items"):
                        self.feed = d if event == "reset" else self.feed + d
                    else:
                        setattr(self, event, d)
                    if event == "draft":
                        self.drafts.append(d)


async def tool(token: str, name: str, **args) -> tuple[bool, str]:
    """Инструмент Gateway, как его зовёт claude: (ошибка ли, текст)."""
    async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"}) as s, s.post(
            GATEWAY + "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}) as r:
        d = await r.json()
    if "error" in d:  # такого инструмента у агента нет
        return True, d["error"]["message"]
    res = d["result"]
    return res.get("isError", False), res["content"][0]["text"]


def run(test) -> None:
    async def go() -> None:
        try:
            await asyncio.wait_for(test(), 110)
        except BaseException:
            traceback.print_exc()
            os._exit(1)
        print("ok", flush=True)
        os._exit(0)  # коробка сама не заканчивается

    asyncio.run(go())
