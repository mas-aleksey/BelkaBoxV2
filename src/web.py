"""Панель: разговоры агентов из Postgres коробки, лента сессии из jsonl claude, ответ и одобрения.

Своего логина нет: порт слушает только 127.0.0.1, наружу — через прокси со входом. Ответ чат-агенту
(main, resident) уходит в его живой процесс (live), текст ответа идёт в панель по мере
генерации; остальным — в ту же очередь, что ответ из Telegram, прогон идёт в LXC. Ответ
из панели в тему не пишется, карточки действий — пишутся и правятся вместе с панелью.
POST принимает только application/json: форма с чужого сайта его не пошлёт.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import time
from functools import partial
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import aiohttp
from aiohttp import web
from dbos import DBOS

import actions
import agents
import browser
import notes
import render
import schedules
import threads
import tg
import live
import transcript

log = logging.getLogger("web")
PAGE = Path(__file__).with_name("web.html")
NOVNC = Path("/opt/novnc")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DUMPS = partial(json.dumps, default=str)  # даты
EDITABLE = ("subject", "body")  # to и account не правятся: send_to проверен при предложении


MARK = re.compile(r"\n\n(?:Сообщение человека|Задача от агента [^\n]+):\n")  # preflight — тоже расписание
TITLES: dict[str, str] = {}  # session → заголовок строки списка; первое сообщение не меняется


def jsonl(agent: str, session: str | None) -> Path | None:
    files = list((agents.claude_dir(agent) / "projects").glob(f"*/{session}.jsonl")) if session else []
    return files[0] if files else None


TASK = {"failed": "упала", "stopped": "остановлена", "killed": "остановлена"}  # остальное — «завершилась»


def service(d: dict, text: str) -> dict | None:
    """Запись от имени человека, которую сделал сам claude. line — волна: ход разговора изменился;
    note — серая «↳», подписи из старой панели; пустой text — не показывать. None — писал человек."""
    if d.get("isCompactSummary"):
        return {"role": "line", "text": "разговор сжат"}
    if text.startswith("[Request interrupted by user"):
        return {"role": "line", "text": "остановлено"}
    if m := re.match(r"<local-command-stdout>Set model to `(.+?)`", text):
        return {"role": "line", "text": "модель: " + next((x["name"] for x in agents.CATALOG if x["id"] == m[1]), m[1])}
    if text.startswith(("<local-command-caveat>", "<command-name>/model<")):  # модель меняет панель — линия выше
        return {"role": "note", "text": ""}
    if d.get("isMeta"):
        return transcript._meta(text)
    if text.startswith("<") and (x := transcript._prompt(text))["text"] != text:  # команда или уведомление
        if text.startswith("<task-notification>"):  # с него начинается ход без человека: ts — его начало
            x["ts"] = d.get("timestamp")
            if m := re.search(r"<status>(\w+)</status>", text):
                x["text"] = x["text"].replace("завершилась", TASK.get(m[1], "завершилась"), 1)
        return x if x["role"] == "note" else {**x, "ts": d.get("timestamp")}
    return None


def items(d: dict) -> list[dict]:
    """Реплики одной записи jsonl: человек, ответы агента, шаги инструментов и их результаты,
    разбор шагов — `transcript`, `render`. Думание — мимо."""
    c, ts = (d.get("message") or {}).get("content"), d.get("timestamp")
    if d.get("type") == "user":
        text = c if isinstance(c, str) else "\n".join(b.get("text", "") for b in c or [] if b.get("type") == "text")
        if text.strip() and (x := service(d, text.strip())):
            return [x] if x["text"] else []
    if d.get("type") == "user" and isinstance(c, str):
        return [{"role": "user", "text": c.partition(agents.ASK)[0].partition(actions.TOLD)[0], "ts": ts}]
    if d.get("type") == "user" and isinstance(c, list):  # результат вписывается в свой шаг по id
        return [{**(transcript._out(b) or {"text": "", "err": False}), "role": "result", "id": b.get("tool_use_id"),
                 "ts": ts, "diff": not b.get("is_error") and transcript._diff(d.get("toolUseResult")) or None}
                for b in c if b.get("type") == "tool_result"]
    out = []
    for b in c if d.get("type") == "assistant" and isinstance(c, list) else []:
        if b.get("type") == "text":
            t = b["text"].strip()
            if t == "No response requested." and d["message"].get("model") == "<synthetic>":  # заглушка самого claude
                continue
            if (m := agents.parse(t)["message"]) != t:  # JSON-итог: в панели — ответ над ним, нет ответа — message
                t = t.rpartition("\n")[0].strip() or m
            out.append({"role": "agent", "text": t, "ts": ts})
        elif b.get("type") == "tool_use":
            name, inp = b.get("name", "?").rpartition("__")[2], b.get("input") or {}  # mcp__box__ws_write → ws_write
            if (arg := str(render.first_arg(name, inp))) == name:  # аргумента с известным ключом нет — весь вызов
                arg = json.dumps(inp, ensure_ascii=False)
            desc = inp.get("description") if name == "Bash" else inp.get("file_path") if name in transcript.FILE_TOOLS else None
            out.append({"role": "tool", "icon": render.ICONS.get(name, "🔧"), "name": name, "id": b.get("id"),
                        "text": render.clip(arg, 200), "full": render.strip_ansi(arg).strip()[:transcript.FULL_ARG],
                        "desc": render.clip(desc, 200) if isinstance(desc, str) and desc.strip() else None, "ts": ts})
    return out


def tail(agent: str, session: str | None, off: int = 0) -> tuple[list[dict], int]:
    """Реплики с байта off и оффсет для следующего раза. Недописанная последняя строка ждёт."""
    if not (f := jsonl(agent, session)):
        return [], 0
    with f.open("rb") as h:
        h.seek(off)
        data = h.read()
    out, first = [], off == 0
    for line in data.splitlines(keepends=True):
        try:
            for x in items(json.loads(line)):
                if first and x["role"] == "user":  # первое сообщение — промпт агента, панель его сворачивает
                    first, parts = False, MARK.split(x["text"])
                    out += [{**x, "role": "prompt", "text": parts[0]}] + ([{**x, "text": parts[-1]}] if len(parts) > 1 else [])
                else:
                    out.append(x)
        except ValueError:
            if not line.endswith(b"\n"):
                break
        off += len(line)
    return out, off


def history(agent: str, session: str | None) -> list[dict]:
    return tail(agent, session)[0]


def title(agent: str, session: str | None, chat: bool = False, running: bool = False) -> str:
    """Заголовок строки без имени. У чат-агента (chat) — первое сообщение человека. У прогона — title из
    итога агента; без него — просьба (текст после маркера первого сообщения), а у прогона по триггеру —
    первая строка message или summary. Итога нет — «по расписанию»."""
    if session not in TITLES and (f := jsonl(agent, session)):
        asked = None
        with f.open() as h:
            for line in h:
                try:
                    d = json.loads(line)
                except ValueError:  # недописанная строка: заголовок найдётся в следующий раз
                    return TITLES.get(session, "…")
                if asked is None and (u := next((x["text"] for x in items(d) if x["role"] == "user"), None)) is not None:
                    parts = MARK.split(u)
                    asked = parts[-1].strip().split("\n")[0][:80] if len(parts) > 1 or chat else ""
                    if chat:
                        TITLES[session] = asked
                        break
                    if running:  # итога ещё нет: не запоминать
                        return asked or "прогон идёт"
                c = (d.get("message") or {}).get("content")
                for b in c if d.get("type") == "assistant" and isinstance(c, list) else []:
                    try:
                        r = json.loads(b.get("text", "").strip().splitlines()[-1]) if b.get("type") == "text" else None
                    except (ValueError, IndexError):
                        r = None
                    if isinstance(r, dict) and (t := str(r.get("title") or asked or r.get("message") or r.get("summary") or "").strip()):
                        TITLES[session] = t.split("\n")[0][:80]
                        break
                if session in TITLES:
                    break
            else:
                if asked is not None:  # прочитан весь: итога с текстом нет
                    TITLES[session] = asked or "по расписанию"
    return TITLES.get(session, "…")


async def name_chats() -> None:
    """Имена разговоров чат-агентов без имени: суть вопроса и первого ответа — один запрос к Haiku
    через доступ воркспейса. Сбой — в лог, повтор на следующем круге."""
    cfgs = {n: c for n, c in agents.configs().items() if live.is_chat(c)}
    for t in await actions.q("SELECT id, agent, session FROM threads WHERE title IS NULL AND session IS NOT NULL "
                             "AND status <> 'running' AND agent = ANY(%s)", list(cfgs)):
        said = [x for x in await asyncio.to_thread(history, t["agent"], t["session"]) if x["role"] in ("prompt", "user", "agent")]
        n = next((i for i, x in enumerate(said) if x["role"] == "agent"), 0)
        if not n:  # ответа ещё нет
            continue
        ask = ("Назови разговор: его суть в 3–6 словах, по-русски. Ответь только названием, без кавычек и точки.\n\n"
               f"<разговор>\nЧеловек: {said[n - 1]['text'][:2000]}\n\nАгент: {said[n]['text'][:2000]}\n</разговор>")
        try:
            acc = agents.access(cfgs[t["agent"]]["access"])
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s, s.post(
                    f"{acc['url']}/v1/messages", headers=agents.headers(acc),
                    json={"model": "claude-haiku-4-5", "max_tokens": 60, "messages": [{"role": "user", "content": ask}]}) as r:
                r.raise_for_status()
                name = (await r.json())["content"][0]["text"].strip().split("\n")[0].strip(' "«».#*')[:80]
            await actions.q("UPDATE threads SET title = %s WHERE id = %s AND title IS NULL", name or None, t["id"])
        except Exception as e:
            log.warning("имя разговора %s: %s", t["id"], str(e) or type(e).__name__)


async def naming() -> None:
    while True:
        try:
            await name_chats()
        except Exception:
            log.exception("имена разговоров")
        await asyncio.sleep(60)


async def rename(req: web.Request) -> web.Response:
    """Имя разговора от человека; пустое — имя снова придумает name_chats."""
    name = str((await body(req)).get("title") or "").strip()[:80] or None
    if not await actions.q("UPDATE threads SET title = %s WHERE id = %s RETURNING id", name, int(req.match_info["id"])):
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


def ws_id(req: web.Request) -> str:
    if (ws := req.match_info["ws"]) not in agents.workspaces():  # и «..» в пути
        raise web.HTTPNotFound()
    return ws


def roots(req: web.Request) -> dict[str, Path]:
    """Что агент видит в своём контейнере: путь в нём → каталог коробки. Воркспейс — глазами главного
    агента (только /workspace), плюс workspace.yaml: его правят человек и ассистент. /CLAUDE.md обычного агента —
    инструкции воркспейса, один файл: агент получает их промптом."""
    if "ws" in req.match_info:
        ws = ws_id(req)
    else:
        if (agent := req.match_info["agent"]) not in agents.names():
            raise web.HTTPNotFound()
        a = agents.load(agent)
        ws = a["workspace"]
        if not a["main"]:
            w = agents.root(ws)
            r = {"/CLAUDE.md": w / "CLAUDE.md", "/agent": a["dir"], "/state": a["state"]}
            r |= {f"/workspace/{d}": w / d for d in ("files", "repos") if (w / d).is_dir()}
            return r | {f"/personal/{d}".rstrip("/"): notes.ROOT / d for d in a["notes"]}
    return {"workspace.yaml": agents.WS / ws / "workspace.yaml", "/workspace": agents.root(ws)}


RO = "/personal"  # заметки пишет только storage; остальное человек правит из панели
ONE = ("/CLAUDE.md", "workspace.yaml")  # корни-файлы
TEXT_MAX = 500_000  # больше — только просмотр и скачивание


def visible(p: Path, root: Path) -> bool:
    """«..» и симлинки наружу — мимо. Скрытое (.env, .claude) видно: панель только у человека за SSO."""
    return p.resolve().is_relative_to(root.resolve())


def target(req: web.Request, path: str) -> tuple[Path, Path, str]:
    """Путь шторки → (файл, корень, имя корня); чужое и наружу — 404."""
    for name, root in roots(req).items():
        if path == name or (path.startswith(name + "/") and name not in ONE):
            f = root / path[len(name) + 1:]
            if visible(f, root):
                return f, root, name
    raise web.HTTPNotFound()


def version(f: Path) -> str:
    st = f.stat()
    return f"{st.st_mtime_ns}-{st.st_size}"


def tree(path: str, d: Path, root: Path, opened: set[str]):
    """Содержимое папки, вглубь — только раскрытые в панели: repos/ целиком — тысячи файлов на каждый ответ."""
    for f in sorted(d.iterdir()):
        p = f"{path}/{f.name}"
        if not visible(f, root):
            continue
        if f.is_dir():
            yield {"path": p, "dir": True}
            if p in opened:
                yield from tree(p, f, root, opened)
        elif f.is_file():
            yield {"path": p, "size": f.stat().st_size}


async def list_files(req: web.Request) -> web.Response:
    """Корни (ro — только чтение), папки (dir) и файлы (size); open — раскрытые папки, глубже них не идём."""
    out, opened = [], set(req.query.getall("open", []))
    for name, root in roots(req).items():
        ro = name.startswith(RO)
        if name == "workspace.yaml":  # служебное: в дереве не видно, правится из карточки воркспейса
            continue
        if name in ONE:
            out.append({"path": name, "size": root.stat().st_size if root.is_file() else 0, "ro": ro})
            continue
        out.append({"path": name, "dir": True, "ro": ro})
        if root.is_dir():
            out += tree(name, root, root, opened)
    return web.json_response(out)


async def read_file(req: web.Request) -> web.Response:
    """Текст до TEXT_MAX с версией для правки; raw — как есть (картинка, PDF), dl — скачать.
    Своё содержимое агентов — под CSP sandbox: html и svg из файлов не исполнят скрипт на странице панели."""
    f, root, name = target(req, req.query.get("path", ""))
    if name in ONE and not f.exists():
        return web.Response(text="", headers={"X-Version": ""})
    if not f.is_file():
        raise web.HTTPNotFound()
    if req.query.get("raw"):
        h = {"X-Content-Type-Options": "nosniff"}
        if f.suffix.lower() != ".pdf":  # просмотрщик PDF в Chrome под sandbox не открывается, скриптов страницы у PDF нет
            h["Content-Security-Policy"] = "sandbox"
        if req.query.get("dl"):
            h["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(f.name)}"
        return web.FileResponse(f, headers=h)
    data, v = f.read_bytes()[:TEXT_MAX + 1], version(f)
    if b"\0" in data[:8000]:
        return web.Response(text="", headers={"X-Binary": "1"})
    h = {} if len(data) > TEXT_MAX else {"X-Version": v}  # обрезанный текст не сохранить: затёр бы хвост
    return web.Response(text=data[:TEXT_MAX].decode(errors="replace"), headers=h)


def ws_of(f: Path) -> str | None:
    """workspace.yaml воркспейса → его имя: проверить после записи."""
    return f.parent.name if f.name == "workspace.yaml" and f.parent.parent == agents.WS else None


def agent_of(f: Path) -> str | None:
    """agent.yaml в папке агента → имя агента: его проверить после записи."""
    return f.parent.name if f.name == "agent.yaml" and f.parent.parent.name == "agents" else None


async def write_file(req: web.Request) -> web.Response:
    """Правка из шторки: save (version — против затирания чужой правки), new, mkdir, rm насовсем.
    Кроме /personal. agent.yaml и workspace.yaml проверяются после записи, кривой — откат и 400."""
    d = await body(req)
    f, root, name = target(req, str(d.get("path") or ""))
    op = d.get("op")
    if name.startswith(RO):
        raise web.HTTPForbidden(text=f"{name} — только чтение")
    if op == "save":
        text = str(d.get("text") or "")
        if (n := len(text.encode())) > (100_000 if f.name == "CLAUDE.md" else TEXT_MAX):  # CLAUDE.md — аргументом, ядро даёт 128 КиБ
            raise web.HTTPRequestEntityTooLarge(TEXT_MAX, n)
        old = f.read_bytes() if f.is_file() else None
        if old is not None and d.get("version") != version(f):
            return web.json_response({"note": "файл изменился, пока вы правили: откройте заново"}, status=409)
        with open(f, "r+" if old is not None else "w", encoding="utf-8") as h:  # тот же inode: открытый у агента файл не отвалится
            h.write(text)
            h.truncate()
        who, ws = agent_of(f), ws_of(f)
        if who or ws:
            try:
                if who or agents.workspace(ws)["main"] is not None:  # у главного поля agent.yaml — в workspace.yaml
                    agents.load(who or ws)
            except Exception as e:
                if not (who and isinstance(e, FileNotFoundError) and str(e.filename).endswith("PROMPT.md")):
                    f.write_bytes(old) if old is not None else f.unlink()
                    return web.json_response({"note": f"{f.name} не принят: {e}"}, status=400)
            import flows

            await flows.reload()
    elif op in ("new", "mkdir"):
        if f.exists() or not f.parent.is_dir():
            return web.json_response({"note": "уже есть" if f.exists() else "нет папки"}, status=409)
        f.mkdir() if op == "mkdir" else f.touch()
    elif op == "rm" and f != root:
        if not f.exists() and not f.is_symlink():
            raise web.HTTPNotFound()
        shutil.rmtree(f) if f.is_dir() and not f.is_symlink() else f.unlink()
        return web.json_response({"ok": True})
    else:
        raise web.HTTPBadRequest()
    st = f.parent.stat()  # как соседи: файлы воркспейса — человеку (1000), staff/states — root-у контейнера агента
    os.chown(f, st.st_uid, st.st_gid)
    return web.json_response({"ok": True, "version": version(f)})


async def ws_new(req: web.Request) -> web.Response:
    d = await body(req)
    return web.json_response({"ws": agents.create(d["title"], d["icon"])})


async def ws_info(req: web.Request) -> web.Response:
    """Карточка воркспейса. Кривой workspace.yaml — ошибка в карточке: его правят оттуда же."""
    ws = ws_id(req)
    try:
        w = agents.workspace(ws)
    except Exception as e:  # ValueError, YAMLError
        return web.json_response({"title": ws, "error": str(e)})
    return web.json_response({"title": w["title"], "icon": w["icon"], "mail": w["mail"], "chat": w["chat"] or tg.CHAT,
                              "browser": "browser" in ((w["main"] or {}).get("permissions") or {})})


async def ws_limits(req: web.Request) -> web.Response:
    """Лимиты доступа воркспейса — отдельно от карточки: запрос к модели, до 30 с."""
    ws = ws_id(req)
    try:
        acc = agents.access(agents.workspace(ws)["access"])
    except Exception as e:  # ValueError, YAMLError
        return web.json_response({"error": str(e)})
    return web.json_response({"limits": await agents.limits(acc)})


def browser_agent(req: web.Request) -> str:
    name = req.match_info["agent"]
    if name not in agents.names() or "browser" not in agents.load(name)["permissions"]:
        raise web.HTTPNotFound()
    return name


async def browser_slash(req: web.Request) -> web.Response:
    raise web.HTTPFound(f"/{browser_agent(req)}/browser/")  # пути noVNC — относительные


async def browser_page(req: web.Request) -> web.StreamResponse:
    """Окно браузера агента — noVNC, его настройки — defaults.json из Dockerfile."""
    browser_agent(req)
    f = (NOVNC / (req.match_info["file"] or "vnc.html")).resolve()
    if not f.is_relative_to(NOVNC) or not f.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(f)


async def browser_ws(req: web.Request) -> web.WebSocketResponse:
    if urlsplit(req.headers.get("Origin", "")).netloc != req.host:  # вебсокет чужой сайт открыл бы без CORS
        raise web.HTTPForbidden()
    async with browser.connect(browser_agent(req), browser.VNC) as p:
        ws = web.WebSocketResponse(heartbeat=30, compress=False)  # телефон пропал без закрытия — окно не держит браузер
        await ws.prepare(req)
        await browser.relay(p, (m.data async for m in ws), ws.send_bytes)
        await ws.close()
    return ws


async def index(req: web.Request) -> web.Response:
    return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})  # после пересборки — сразу новая


def status(t: dict, waits: dict) -> str:
    return "queued" if t["id"] in waits and t["status"] != "running" else t["status"]


async def thread_rows(chats: set[str], waits: dict) -> list[dict]:
    rows = await actions.q(
        "SELECT t.id, t.agent, t.session, t.title, t.key, t.note, t.due, t.error, t.status, t.archived, t.updated_at, (SELECT count(*) FROM pending_actions p "
        "WHERE p.session = t.session AND p.status = 'pending') AS pending "
        "FROM threads t WHERE t.status IN ('need_human', 'waiting') OR t.archived OR t.agent = ANY(%s) OR t.id IN (SELECT id FROM threads ORDER BY updated_at DESC LIMIT 200) "
        "OR t.session IN (SELECT session FROM pending_actions WHERE status = 'pending') ORDER BY t.updated_at DESC", list(chats))
    warm = {c.tid for pool in live.POOL.values() for c in pool if c.proc}  # процесс жив — ответ сразу
    for r in rows:
        session, error = r.pop("session"), r.pop("error")
        # прогон упал до сессии — вместо «…» первая строка ошибки
        r["title"] = r["title"] or (not session and error and error.split("\n")[0][:80]) or await asyncio.to_thread(title, r["agent"], session, r["agent"] in chats, r["status"] == "running")
        r["note"] = r["status"] == "error" and error and error.split("\n")[0][:80] or r["note"]
        r["live"], r["status"] = r["id"] in warm, status(r, waits)
    return rows


async def stream(req: web.Request) -> web.StreamResponse:
    """Живой поток вкладки, раз в секунду: list — список разговоров, reset/items — лента открытого
    разговора (вся или хвост jsonl), meta — сам разговор и карточки действий. list и meta — только
    при изменении. draft — текст ответа живого процесса, сразу по приходу; опустел — сообщение
    дописано в jsonl, лента сразу. Переподключение начинает с полного состояния, Last-Event-ID не нужен."""
    r = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                    "X-Accel-Buffering": "no"})
    await r.prepare(req)
    try:
        await pump(r, int(req.query.get("thread") or 0))
    except aiohttp.ClientConnectionResetError:  # вкладку закрыли
        return r


async def pump(r: web.StreamResponse, tid: int) -> None:
    import flows

    sent, session, off, n = {}, -1, 0, 0  # -1: ленту ещё не отдавали

    async def emit(event: str, data, always: bool = False) -> None:
        s = json.dumps(data, default=str, ensure_ascii=False)
        if always or sent.get(event) != s:
            sent[event] = s
            await r.write(f"event: {event}\ndata: {s}\n\n".encode())

    while True:
        defaults, failing, waits, today = {}, await schedules.failing(), await flows.waiting(), await schedules.today()
        for name, ws in agents.index().items():
            try:
                c = agents.load(name)
                defaults[name] = {"title": c["title"], "model": c["model"], "effort": c["effort"], "workspace": ws, "chat": live.is_chat(c),
                                  "cron": c["cron"], "mail": bool(c["mail"]), "error": failing.get(f"agent-{name}"),
                                  "now": flows.now(name), "today": 0 if c["main"] else today.get(f"agent-{name}", 0)}
            except Exception as e:  # кривой agent.yaml одного агента — не повод ронять панель
                defaults[name] = {"workspace": ws, "error": str(e)}
        spaces = {}
        for w in agents.workspaces():
            try:
                c = agents.workspace(w)
                spaces[w] = {"title": c["title"], "icon": c["icon"]}
            except Exception as e:
                spaces[w] = {"title": w, "icon": "⚠", "error": str(e)}
        await emit("list", {"agents": sorted(defaults), "defaults": defaults, "workspaces": spaces,
                            "models": await agents.models(), "threads": await thread_rows({n for n, d in defaults.items() if d.get("chat")}, waits)})
        if tid and (t := await threads.get(tid)):
            if t["session"] != session:
                session = t["session"]
                feed, off = await asyncio.to_thread(tail, t["agent"], session)
                await emit("reset", feed, True)
            else:
                feed, off = await asyncio.to_thread(tail, t["agent"], session, off)
                if feed:
                    await emit("items", feed, True)
            acts = await actions.q("SELECT id, tool, summary, payload, status, created_at FROM pending_actions "
                                   "WHERE session = %s ORDER BY id", session)
            await emit("meta", {"thread": {**t, "status": status(t, waits)}, "actions": [{**r, "label": actions.STATUS[r["status"]]} for r in acts], "queued": live.queued(tid) or waits.get(tid, []),
                                "starting": live.starting(tid), "hint": live.HINTS.get(tid, ""), "tasks": live.tasks(tid)})
        if (n := n + 1) % 20 == 0:
            await r.write(b": ping\n\n")
        end = time.monotonic() + 1
        while (left := end - time.monotonic()) > 0:
            was = sent.get("draft")
            await emit("draft", live.DRAFTS.get(tid, ""))
            if was not in (None, '""') and sent["draft"] == '""':
                break
            await live.changed(left)


async def body(req: web.Request) -> dict:
    if req.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType()
    return await req.json()


async def send(req: web.Request) -> web.Response:
    """Ответ в разговор (id) или новый разговор с агентом (agent), без Telegram: чат-агенту — в живой
    процесс, новый разговор панель открывает сразу (thread); остальным — в очередь."""
    import flows

    d = await body(req)
    text = str(d.get("text") or "").strip()
    if not text:
        raise web.HTTPBadRequest(text="пустое сообщение")
    opts = {k: d[k] for k in ("model", "effort") if d.get(k)} or None  # пусто — как в agent.yaml
    if opts and (opts.get("model", "opus") not in {*agents.ALIASES, *(m["id"] for m in await agents.models())} or opts.get("effort", "low") not in EFFORTS):
        raise web.HTTPBadRequest(text="нет такой модели или effort")
    if tid := d.get("thread"):
        t = await threads.get(int(tid))
        if not t:
            raise web.HTTPNotFound()
        name, tid = t["agent"], t["id"]
    else:
        name, tid = str(d.get("agent") or ""), None
        if name not in agents.names():
            raise web.HTTPNotFound()
    if live.is_chat(agents.load(name)):
        tid = await live.send(name, text, tid, quiet=True, opts=opts)
        return web.json_response({"ok": True, "thread": tid})
    tid = await flows.enqueue(name, text, tid, quiet=True, opts=opts)
    return web.json_response({"ok": True, **({"thread": tid} if tid else {})})


async def stop(req: web.Request) -> web.Response:
    """Остановить текущий ход разговора, а если его нет — фоновые задачи; у фонового агента — его прогон. Очередь не трогается."""
    import flows

    if not (t := await threads.get(int(req.match_info["id"]))):
        raise web.HTTPNotFound()
    return web.json_response({"ok": flows.stop(t["agent"], t["id"]) or await live.interrupt(t["id"])})


UPLOAD_MAX = 50 * 2**20


async def upload(req: web.Request) -> web.Response:
    """Вложение к сообщению: в files/uploads/ воркспейса агента; ответ — путь, как его видит агент."""
    if req.headers.get("X-Upload") != "1":  # multipart идёт без preflight: свой заголовок чужой сайт не пошлёт
        raise web.HTTPForbidden()
    if (name := req.query.get("agent", "")) not in agents.names():
        raise web.HTTPNotFound()
    a = agents.load(name)
    part = await (await req.multipart()).next()
    if not part or part.name != "file":
        raise web.HTTPBadRequest(text="нет файла")
    dst, path = agents.upload(a["workspace"], unquote(part.filename or "file"))
    size = 0
    with dst.open("wb") as f:
        while chunk := await part.read_chunk():
            if (size := size + len(chunk)) > UPLOAD_MAX:
                f.close()
                dst.unlink()
                raise web.HTTPRequestEntityTooLarge(max_size=UPLOAD_MAX, actual_size=size)
            f.write(chunk)
    return web.json_response({"path": path})


async def remove(req: web.Request) -> web.Response:
    """Удалить разговор: строку, решённые карточки и файлы сессии; с нерешёнными действиями — нельзя.
    ponytail: идущий прогон не проверяется — его итог запишется в никуда, журнал создастся заново."""
    rows = await threads.delete("id = %s", int(req.match_info["id"]))
    if not rows:
        return web.json_response({"note": "Нет такого разговора или в нём есть нерешённые действия"}, status=409)
    agents.forget(rows[0]["agent"], rows[0]["session"])
    live.drop(int(req.match_info["id"]))
    return web.json_response({"ok": True})


async def done(req: web.Request) -> web.Response:
    """Человек закрыл задачу: разговор — в готовые, агент не запускается."""
    await body(req)  # не JSON — чужая форма
    await actions.q("UPDATE threads SET status = 'ok', updated_at = now() WHERE id = %s AND status IN ('need_human', 'waiting', 'error')", int(req.match_info["id"]))
    return web.json_response({"ok": True})


async def archive(req: web.Request) -> web.Response:
    """В архив и обратно (on). Идущий и ждущий кого-то разговор не убирается: про него забыли бы."""
    on = bool((await body(req)).get("on"))
    if not await actions.q("UPDATE threads t SET archived = %s WHERE id = %s AND NOT (%s AND (status IN ('running', 'need_human', 'waiting') OR EXISTS "
                           "(SELECT 1 FROM pending_actions p WHERE p.session = t.session AND p.status = 'pending'))) RETURNING id",
                           on, int(req.match_info["id"]), on):
        return web.json_response({"note": "Разговор ещё идёт или чего-то ждёт"}, status=409)
    return web.json_response({"ok": True})


async def list_schedules(req: web.Request) -> web.Response:
    return web.json_response(await schedules.listing(), dumps=DUMPS)


async def agent_info(req: web.Request) -> web.Response:
    """Шторка агента: паспорт, расписание (если есть cron), последний запуск и последний с работой.
    У главного cron — скрипт «Разбор дня» со своей карточкой, здесь его нет."""
    name = req.match_info["name"]
    if name not in agents.names():
        raise web.HTTPNotFound()
    c = agents.load(name)
    job = "" if c["main"] else f"agent-{name}"
    sched = next((s for s in await schedules.listing() if s["name"] == job), None)
    last, work = [next(iter(await schedules.runs(job, 1, w)), None) for w in (False, True)]
    out = {k: c[k] for k in ("model", "effort", "retention_days", "mail", "resident", "workspace")} | {
        "cron": job and c["cron"], "schedule": sched and {k: sched[k] for k in ("name", "status", "next")}, "last": last, "work": work,
        "stats": await schedules.stats(job)}
    return web.json_response(out, dumps=DUMPS)


async def schedule(req: web.Request) -> web.Response:
    """pause|resume|run|stop; «запустить» — разовый прогон, пауза при этом остаётся; stop — идущий прогон агента."""
    import flows

    name, action = req.match_info["name"], (await body(req)).get("action")
    if action == "stop":  # и у агента без расписания
        return web.json_response({"ok": flows.stop(name.removeprefix("agent-"))})
    if not await DBOS.get_schedule_async(name):
        return await mail_trigger(name, action)
    if action == "pause":
        await DBOS.pause_schedule_async(name)
    elif action == "resume":
        await DBOS.resume_schedule_async(name)
    elif action == "run":
        await asyncio.to_thread(DBOS.trigger_schedule, name)
    else:
        raise web.HTTPBadRequest(text="action: pause|resume|run")
    return web.json_response({"ok": True})


async def mail_trigger(name: str, action: str) -> web.Response:
    """Те же pause|resume|run для агента только с trigger.mail, без cron."""
    import flows

    agent = name.removeprefix("agent-")
    if agent == name or agent not in agents.names() or not agents.load(agent)["mail"]:
        raise web.HTTPNotFound()
    if action not in ("pause", "resume", "run"):
        raise web.HTTPBadRequest(text="action: pause|resume|run")
    if action != "run":
        await schedules.pause(agent, action == "pause")
    if action != "pause":  # «Включить» — сразу прогон: письма за паузу видны по курсору preflight
        await flows.enqueue(agent, None, once=action == "run")
    return web.json_response({"ok": True})


async def act(req: web.Request) -> web.Response:
    """Правка subject/body, затем approve|reject. Строка меняется, только пока она pending."""
    d = await body(req)
    aid, verdict = int(req.match_info["id"]), d.get("verdict")
    if edits := {k: str(d[k]) for k in EDITABLE if k in d}:
        rows = await actions.q("UPDATE pending_actions SET payload = payload || %s::jsonb, updated_at = now() "
                               "WHERE id = %s AND status = 'pending' AND tool = 'send_mail' RETURNING *",
                               json.dumps(edits), aid)
        if not rows:
            return web.json_response({"note": "Уже решено или не письмо"}, status=409)
        await tg.sync_card(rows[0])
    if verdict not in ("approve", "reject"):
        return web.json_response({"note": "сохранено"})
    row = await actions.decide(aid, verdict)
    if not row:
        return web.json_response({"note": "Уже решено"}, status=409)
    note = await actions.execute(row) if verdict == "approve" else tg.DONE["reject"]
    await tg.sync_card(row, f"{note} (панель)")
    return web.json_response({"note": note})


def app() -> web.Application:
    a = web.Application(middlewares=[only_traefik])
    a.router.add_get("/", index)
    a.router.add_get("/style.css", lambda r: web.FileResponse(PAGE.with_name("style.css")))
    a.router.add_get("/md.js", lambda r: web.FileResponse(PAGE.with_name("md.js")))
    a.router.add_get("/api/stream", stream)
    a.router.add_get("/api/files/{agent}", list_files)
    a.router.add_get("/api/file/{agent}", read_file)
    a.router.add_post("/api/file/{agent}", write_file)
    a.router.add_post("/api/workspaces", ws_new)
    a.router.add_get("/api/workspaces/{ws}", ws_info)
    a.router.add_get("/api/workspaces/{ws}/limits", ws_limits)
    a.router.add_get("/api/workspaces/{ws}/file", read_file)
    a.router.add_post("/api/workspaces/{ws}/file", write_file)
    a.router.add_post("/api/send", send)
    a.router.add_post("/api/upload", upload)
    a.router.add_post("/api/threads/{id}/stop", stop)
    a.router.add_post(r"/api/threads/{id:\d+}/title", rename)
    a.router.add_post(r"/api/threads/{id:\d+}/done", done)
    a.router.add_post(r"/api/threads/{id:\d+}/archive", archive)
    a.router.add_post("/api/actions/{id}", act)
    a.router.add_get("/api/schedules", list_schedules)
    a.router.add_get("/api/agents/{name}", agent_info)
    a.router.add_post("/api/schedules/{name}", schedule)
    a.router.add_get("/{agent}/browser", browser_slash)
    a.router.add_get("/{agent}/browser/websockify", browser_ws)
    a.router.add_get("/{agent}/browser/{file:.*}", browser_page)
    a.router.add_delete(r"/api/threads/{id:\d+}", remove)  # DELETE чужой сайт без CORS не пошлёт
    return a


def gateway_ip() -> str:
    """Шлюз маршрута по умолчанию: с него приходит опубликованный порт (ssh -L)."""
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        f = line.split()
        if f[1] == "00000000":
            return socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
    return ""


@web.middleware
async def only_traefik(req: web.Request, handler):
    """Своего логина нет, а рядом в сети — агенты: одобрение действия из соседнего
    контейнера обошло бы человека. Пускать только Traefik (за ним SSO), ssh -L и localhost.
    ponytail: Traefik ищется по имени на каждый запрос — дёшево, поток держит одно соединение."""
    peer = req.remote or ""
    try:
        traefik = {i[4][0] for i in await asyncio.get_running_loop().getaddrinfo("traefik", None)}
    except OSError:
        traefik = set()
    if peer not in traefik | {"127.0.0.1", gateway_ip()}:
        raise web.HTTPForbidden()
    return await handler(req)


async def start(port: int) -> None:
    runner = web.AppRunner(app(), access_log=None)  # своего лога у панели нет
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    live.TASKS.add(asyncio.ensure_future(naming()))
    log.info("панель на :%s", port)
