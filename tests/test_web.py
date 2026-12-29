"""Лента панели из jsonl сессии: человек без хвоста RESULT, агент — message из JSON, инструменты коротко.

Запуск: python3 tests/test_web.py.
"""
import asyncio
import json
import logging
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import agents  # noqa: E402
import web  # noqa: E402

agents.WS = Path(tempfile.mkdtemp())
STATE, HOME = agents.staff("w") / "states" / "a", agents.staff("w") / "agents" / "a"
agents.index = lambda: {"a": "w"}
f = STATE / ".claude" / "projects" / "-x" / "s1.jsonl"
f.parent.mkdir(parents=True)
lines = [
    {"type": "user", "message": {"content": "привет" + web.actions.TOLD + "#1 — отклонено" + agents.RESULT}},
    {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "хм"},
                                                  {"type": "tool_use", "name": "read_message", "input": {"uid": 1}}]}},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "письмо"}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": json.dumps(
        {"status": "ok", "message": "📦 DPD — посылка", "summary": "1 письмо"}, ensure_ascii=False)}]}},
]
f.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines))
h = web.history("a", "s1")
assert [(x["role"], x["text"]) for x in h] == [
    ("prompt", "привет"), ("tool", '{"uid": 1}'), ("result", "письмо"), ("agent", "📦 DPD — посылка")], h
assert web.history("a", None) == [] and web.history("a", "нет") == []

# Хвост: с оффсета только новое; недописанная строка ждёт, дописанная приходит.
_, off = web.tail("a", "s1")
with f.open("a") as h:
    h.write("\n" + json.dumps({"type": "user", "message": {"content": "ещё"}}, ensure_ascii=False) + '\n{"type": "assi')
new, off2 = web.tail("a", "s1", off)
assert [x["text"] for x in new] == ["ещё"] and off2 < f.stat().st_size, (new, off2)
with f.open("a") as h:
    h.write('stant", "message": {"content": [{"type": "text", "text": "ок"}]}}\n')
assert [x["text"] for x in web.tail("a", "s1", off2)[0]] == ["ок"]

# Первое сообщение с маркером: промпт отдельно (панель сворачивает), текст человека — как реплика.
f.with_name("s5.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "ПРОМПТ\n\nСообщение человека:\nкупи"}},
                                              ensure_ascii=False) + "\n")
assert [(x["role"], x["text"]) for x in web.history("a", "s5")] == [("prompt", "ПРОМПТ"), ("user", "купи")]

# Заголовок: текст после маркера, первая строка; без маркера — первая строка итога (message,
# пустой — summary); итога нет — по расписанию.
g = f.with_name("s2.jsonl")
g.write_text(json.dumps({"type": "user", "message": {"content": "ПРОМПТ\n\nСообщение человека:\nкупи хлеб\nи молоко"
                                                                 + agents.RESULT}}, ensure_ascii=False))
assert web.title("a", "s2") == "купи хлеб", web.title("a", "s2")
f.with_name("s3.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "П\n\nНовое по проверке preflight:\n{}"}}))
assert web.title("a", "s3", running=True) == "прогон идёт"  # не запоминается: итог ещё будет
assert web.title("a", "s3") == "по расписанию"
f.with_name("s4.jsonl").write_text('{"type": "us')
assert web.title("a", "s4") == "…"
assert web.title("a", "s1") == "📦 DPD — посылка" and web.title("a", None) == "…"
f.with_name("s6.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
    {"type": "user", "message": {"content": "П"}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "думаю\n" + json.dumps(
        {"status": "ok", "message": "", "summary": "письмо исходящее\nвторая"}, ensure_ascii=False)}]}}]))
assert web.title("a", "s6") == "письмо исходящее", web.title("a", "s6")
# title итога — главнее и сообщения, и просьбы человека; пока прогон идёт — просьба.
f.with_name("s8.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
    {"type": "user", "message": {"content": "П\n\nСообщение человека:\nвозьми тикет"}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": json.dumps(
        {"status": "ok", "title": "ABC-7: MR открыт", "message": "Взял тикет", "summary": "с"}, ensure_ascii=False)}]}}]))
assert web.title("a", "s8", running=True) == "возьми тикет"
assert web.title("a", "s8") == "ABC-7: MR открыт", web.title("a", "s8")

# Хвост прежней редакции RESULT тоже срезается.
assert web.items({"type": "user", "message": {"content": "привет" + web.ASK + '{"status": старое'}})[0]["text"] == "привет"

# Чат-агент: без маркера первое сообщение — от человека.
f.with_name("s7.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
    {"type": "user", "message": {"content": "как дела\nвторая"}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "хорошо"}]}}]))
assert web.title("a", "s7", True) == "как дела", web.title("a", "s7", True)

# Файлы обычного агента: /agent, /state, files/ воркспейса, разрешённые папки personal; скрытое, выход из корня и чужое — нет.
from aiohttp import web as aw  # noqa: E402
from aiohttp.test_utils import make_mocked_request  # noqa: E402

import notes  # noqa: E402

notes.ROOT = Path(tempfile.mkdtemp())
HOME.mkdir(parents=True)
(HOME / "PROMPT.md").write_text("промпт")
(STATE / "lessons.md").write_text("урок")
(agents.root("w") / "files").mkdir()
(agents.root("w") / "files" / "brief.md").write_text("бриф")
(agents.WS / "w" / "workspace.yaml").write_text("title: W\n")
(notes.ROOT / "purchases").mkdir()
(notes.ROOT / "purchases" / "x.md").write_text("покупка")
(notes.ROOT / "family").mkdir()
(notes.ROOT / "family" / "secret.md").write_text("нельзя")
(STATE / "out").symlink_to(notes.ROOT / "family")
agents.names = lambda: ["a"]
agents.load = lambda n: {"notes": ["purchases"], "dir": HOME, "state": STATE, "workspace": "w", "resident": False,
                         "main": False}


def req(url, match={"agent": "a"}, **q):
    from urllib.parse import urlencode
    return make_mocked_request("GET", f"{url}?{urlencode(q)}", match_info=match)


files = json.loads(asyncio.run(web.list_files(req("/api/files/a"))).text)
assert [(f["path"], f.get("ro")) for f in files if "/.claude/" not in f["path"] + "/"] == [
    ("/CLAUDE.md", False), ("/agent", False), ("/agent/PROMPT.md", None), ("/state", False),
    ("/state/lessons.md", None), ("/workspace/files", False), ("/workspace/files/brief.md", None),
    ("/personal/purchases", True), ("/personal/purchases/x.md", None)], files
# Файлы воркспейса — глазами главного: workspace.yaml и весь /workspace, скрытые тоже; путь наружу — 404.
w = {"ws": "w"}
(agents.root("w") / ".env").write_text("K=v\n")
paths = [f["path"] for f in json.loads(asyncio.run(web.list_files(req("/api/workspaces/w/files", w))).text)]
assert paths[0] == "/workspace" and "workspace.yaml" not in paths, paths  # он — в карточке
assert {"/workspace/.env", "/workspace/files"} <= set(paths) and "/workspace/files/brief.md" not in paths, paths
# Внутрь — только раскрытые; исчезнувшая и чужая папка в open не мешают.
r = make_mocked_request("GET", "/api/workspaces/w/files?open=/workspace/files&open=/workspace/gone&open=/workspace/../..", match_info=w)
paths = [f["path"] for f in json.loads(asyncio.run(web.list_files(r)).text)]
assert "/workspace/files/brief.md" in paths and "/workspace/staff/states" not in paths and not any(".." in p for p in paths), paths
assert asyncio.run(web.read_file(req("/api/workspaces/w/file", w, path="/workspace/files/brief.md"))).text == "бриф"
assert asyncio.run(web.read_file(req("/api/workspaces/w/file", w, path="/workspace/.env"))).text == "K=v\n"
assert asyncio.run(web.read_file(req("/api/workspaces/w/file", w, path="workspace.yaml"))).text == "title: W\n"
# У главного, даже admin, шторка агента та же, что у воркспейса: только /workspace.
(agents.WS / "w" / "workspace.yaml").write_text("title: W\nadmin: true\nmain: {}\n")
plain = agents.load
agents.load = lambda n: {**plain(n), "main": True}
roots = lambda m: list(web.roots(req("/x", m)))
assert roots(w) == roots({"agent": "a"}) == ["workspace.yaml", "/workspace"], roots(w)
agents.load = plain
(agents.WS / "w" / "workspace.yaml").write_text("title: W\n")
# Лента: ответ агента — текст над JSON-итогом, даже при пустом message; один итог — его message.
said = lambda text: web.items({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})[0]["text"]
assert said('Ответ.\n\n{"status": "ok", "message": "", "summary": "s"}') == "Ответ."
assert said('{"status": "ok", "message": "м", "summary": "s"}') == "м" and said("просто текст") == "просто текст"
# Служебные записи claude: волна (line), «↳» (note) или команда человека; пометка и эхо /model — мимо.
user = lambda text, **k: [(x["role"], x["text"]) for x in web.items({"type": "user", "message": {"content": text}, **k})]
assert user("<local-command-stdout>Set model to `claude-opus-5-6`</local-command-stdout>") == [("line", "модель: claude-opus-5-6")]
assert user("<local-command-caveat>…", isMeta=True) == user("<command-name>/model</command-name>") == []
assert user("привет") == [("user", "привет")] and user("<b>привет</b>") == [("user", "<b>привет</b>")]
assert user("Кратко: было…", isCompactSummary=True) == [("line", "разговор сжат")]
assert user([{"type": "text", "text": "[Request interrupted by user for tool use]"}]) == [("line", "остановлено")]
assert user([{"type": "text", "text": "Base directory for this skill: /opt/box/x/box-dev\n\n# Т"}], isMeta=True) == [("note", "скилл box-dev")]
assert user("[Image: original 1320x2682, displayed at 984x2000.]", isMeta=True) == [("note", "картинка 1320×2682")]
assert user("новая запись", isMeta=True) == [("note", "новая запись")]
assert user("<command-name>/compact</command-name>\n<command-args></command-args>") == [("user", "/compact")]
task = "<task-notification>\n<status>%s</status>\n<summary>сборка</summary>\n</task-notification>"
assert [user(task % s)[0] for s in ("completed", "stopped", "failed")] == [
    ("note", f"фоновая задача {w}: сборка") for w in ("завершилась", "остановлена", "упала")]
assert web.items({"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}}) == []
# Шаг: имя без mcp-префикса, у Bash описание; результат — по id вызова, ошибка помечена.
step = web.items({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls", "description": "Список"}},
    {"type": "tool_use", "id": "t2", "name": "mcp__box__ws_write", "input": {"path": "agents/x/PROMPT.md"}}]}})
assert [(x["name"], x["icon"], x["desc"], x["text"]) for x in step] == [
    ("Bash", "🖥", "Список", "ls"), ("ws_write", "🔧", None, "agents/x/PROMPT.md")], step
res = web.items({"type": "user", "message": {"content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": "a\nb"},
    {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": "нет"}], "is_error": True}]}})
assert [(x["role"], x["id"], x["text"], x["err"]) for x in res] == [("result", "t1", "a\nb", False),
                                                                    ("result", "t2", "нет", True)], res
# Дифф правки — у результата Edit из toolUseResult; у ошибки — нет.
edit = lambda err: web.items({"type": "user", "toolUseResult": {"structuredPatch": [
    {"oldStart": 3, "newStart": 3, "lines": ["-a", "+b"]}]}, "message": {"content": [
    {"type": "tool_result", "tool_use_id": "t3", "content": "ok", "is_error": err}]}})[0]["diff"]
assert edit(False)["hunks"] == [{"o": 3, "n": 3, "lines": ["-a", "+b"]}] and edit(True) is None, edit(False)


# Вложение — в files/uploads/ воркспейса, имя без пути; без своего заголовка — 403.
async def up():
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
    app = aw.Application()
    app.router.add_post("/u", web.upload)

    def _form():
        f = aiohttp.FormData()
        f.add_field("file", b"png", filename="../a.png")
        return f
    async with TestClient(TestServer(app)) as c:
        ok = await (await c.post("/u?agent=a", data=_form(), headers={"X-Upload": "1"})).json()
        return ok["path"], (await c.post("/u?agent=a", data=_form())).status

path, denied = asyncio.run(up())
saved = agents.root("w") / "files" / "uploads" / path.rpartition("/")[2]
assert path.startswith("/workspace/files/uploads/") and path.endswith("-a.png") and saved.read_bytes() == b"png", path
assert denied == 403


# Правка из шторки: save с версией (чужая правка — 409), new, mkdir, rm; /state — 403; кривой agent.yaml — откат.
async def edit_files():
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
    app = aw.Application()
    app.router.add_get("/api/file/{agent}", web.read_file)
    app.router.add_post("/api/file/{agent}", web.write_file)
    async with TestClient(TestServer(app)) as c:
        op = lambda **b: c.post("/api/file/a", json=b)
        r = await c.get("/api/file/a", params={"path": "/workspace/files/brief.md"})
        v = r.headers["X-Version"]
        assert (await op(op="save", path="/workspace/files/brief.md", text="новый", version="0-0")).status == 409
        r = await op(op="save", path="/workspace/files/brief.md", text="новый", version=v)
        assert r.status == 200 and (agents.root("w") / "files" / "brief.md").read_text() == "новый"
        assert (await op(op="save", path="/personal/purchases/x.md", text="x")).status == 403
        assert (await op(op="new", path="/agent/.env")).status == 200 and (HOME / ".env").exists()
        (HOME / ".env").unlink()
        assert (await op(op="mkdir", path="/workspace/files/d")).status == 200
        assert (await op(op="new", path="/workspace/files/d/n.md")).status == 200
        assert (await op(op="new", path="/workspace/files/d/n.md")).status == 409
        assert (await op(op="save", path="/CLAUDE.md", text="всем")).status == 200
        assert (agents.root("w") / "CLAUDE.md").read_text() == "всем"
        assert (await op(op="rm", path="/workspace/files")).status == 400  # корень не удалить
        assert (await op(op="rm", path="/workspace/files/d")).status == 200 and not (agents.root("w") / "files" / "d").exists()
        assert (await op(op="new", path="/workspace/files/../x")).status == 404
        (HOME / "agent.yaml").write_text("model: haiku\n")
        v = (await c.get("/api/file/a", params={"path": "/agent/agent.yaml"})).headers["X-Version"]
        bad = agents.load
        calls = iter([bad("a")])  # первый load — корни шторки, второй — проверка agent.yaml
        agents.load = lambda n: next(calls, None) or (_ for _ in ()).throw(ValueError("limits.x — целое"))
        r = await op(op="save", path="/agent/agent.yaml", text="limits: {x: 0}\n", version=v)
        agents.load = bad
        assert r.status == 400 and (HOME / "agent.yaml").read_text() == "model: haiku\n", await r.text()
        (HOME / "agent.yaml").unlink()
        (agents.root("w") / "files" / "p.html").write_text("<script>")
        r = await c.get("/api/file/a", params={"path": "/workspace/files/p.html", "raw": "1"})
        assert r.headers["Content-Security-Policy"] == "sandbox", r.headers

web.os.chown = lambda *a: None  # тест не root
asyncio.run(edit_files())


# workspace.yaml из шторки воркспейса: кривой — откат и 400.
async def edit_ws():
    from aiohttp.test_utils import TestClient, TestServer
    app = aw.Application()
    app.router.add_get("/api/workspaces/{ws}/file", web.read_file)
    app.router.add_post("/api/workspaces/{ws}/file", web.write_file)
    async with TestClient(TestServer(app)) as c:
        v = (await c.get("/api/workspaces/w/file", params={"path": "workspace.yaml"})).headers["X-Version"]
        r = await c.post("/api/workspaces/w/file", json={"op": "save", "path": "workspace.yaml", "text": "mail: x\n", "version": v})
        assert r.status == 400 and (agents.WS / "w" / "workspace.yaml").read_text() == "title: W\n", await r.text()
        # блок main — поля agent.yaml главного: проверяются его загрузкой, кривой — откат
        mock = agents.load
        agents.load = lambda n: (_ for _ in ()).throw(ValueError(f"{n}: limits"))
        v = (await c.get("/api/workspaces/w/file", params={"path": "workspace.yaml"})).headers["X-Version"]
        r = await c.post("/api/workspaces/w/file", json={"op": "save", "path": "workspace.yaml", "text": "main: {}\n", "version": v})
        agents.load = mock
        assert r.status == 400 and "w: limits" in await r.text() and (agents.WS / "w" / "workspace.yaml").read_text() == "title: W\n"
        r = await c.post("/api/workspaces/w/file", json={"op": "save", "path": "/workspace/.env", "text": "K=2\n",
                                                         "version": web.version(agents.root("w") / ".env")})
        assert r.status == 200 and (agents.root("w") / ".env").read_text() == "K=2\n"


asyncio.run(edit_ws())


async def new_ws():  # «+» в панели: имя папки из названия, занятое — с номером
    from aiohttp.test_utils import TestClient, TestServer
    app = aw.Application()
    app.router.add_post("/api/workspaces", web.ws_new)
    async with TestClient(TestServer(app)) as c:
        async def add(title): return (await (await c.post("/api/workspaces", json={"title": title, "icon": ""})).json())["ws"]
        made = [await add(t) for t in ("Поездки: лето", "Поездки: лето", "../x", "🏝", "Объезд " * 9)]
    assert made == ["poezdki-leto", "poezdki-leto-2", "x", "ws", "obezd-obezd-obezd-obezd-obez"], made
    assert all(agents.NAME.fullmatch(m) for m in made)
    w = agents.workspace("poezdki-leto")
    assert w["main"] and w["title"] == "Поездки: лето"
    d = agents.root("poezdki-leto")
    (d / "x").mkdir()
    assert (d / "x").stat().st_mode & 0o070 == 0o070  # права наследуются
    for m in made:
        web.shutil.rmtree(agents.WS / m)


asyncio.run(new_ws())
# Карточка воркспейса: своей группы нет — общая; кривой файл — ошибка в карточке, а не 500.
info = lambda: json.loads(asyncio.run(web.ws_info(req("/api/workspaces/w", w))).text)
assert info() == {"title": "W", "icon": "W", "mail": [], "chat": web.tg.CHAT, "browser": False}
(agents.WS / "w" / "workspace.yaml").write_text("mail: x\n")
assert "mail" in info()["error"]
(agents.WS / "w" / "workspace.yaml").write_text("title: W\n")
for match, path in (({"ws": ".."}, "/workspace/w/workspace.yaml"), (w, "/workspace/../workspace.yaml")):
    try:
        asyncio.run(web.read_file(req("/x", match, path=path)))
        raise AssertionError(match)
    except aw.HTTPNotFound:
        pass
assert asyncio.run(web.read_file(req("/api/file/a", path="/state/lessons.md"))).text == "урок"
for bad in ("/state/../../etc/passwd", "/personal/purchases/../family/secret.md",
            "/state/out/secret.md", "/personal/family/secret.md", "/etc/passwd"):
    try:
        asyncio.run(web.read_file(req("/api/file/a", path=bad)))
        raise AssertionError(bad)
    except aw.HTTPNotFound:
        pass
# Удаление: строка ушла — файлы сессии удалены (подробно — agents.forget в test_agents); БД отказала — 409, файлы на месте.
import threads  # noqa: E402

(f.parent / "s2").mkdir()
rows = [[{"agent": "a", "session": "s2"}], []]


async def fake_q(sql, *args):
    assert "DELETE FROM threads" in sql and "pending_actions" in sql and args == (7,), (sql, args)
    return rows.pop(0)

threads.q = fake_q
rm = lambda: asyncio.run(web.remove(make_mocked_request("DELETE", "/api/threads/7", match_info={"id": "7"})))
assert rm().status == 200 and not g.exists() and not (f.parent / "s2").exists()
assert rm().status == 409 and f.exists()

# Карточка агента: последний запуск — любой, work — последний непустой.
import actions  # noqa: E402
import schedules  # noqa: E402

agents.load = lambda n: {"model": "sonnet", "effort": None, "retention_days": 14, "cron": None, "mail": [], "resident": False, "workspace": "w", "permissions": {}}
schedules.listing = lambda: asyncio.sleep(0, [])
schedules.stats = lambda name: asyncio.sleep(0, [])
actions.q = lambda sql, *a: asyncio.sleep(0, [{"status": "ok"}] if "<> 'skipped'" in sql else [{"status": "skipped"}])
d = json.loads(asyncio.run(web.agent_info(make_mocked_request("GET", "/api/agents/a", match_info={"name": "a"}))).body)
assert d["last"] == {"status": "skipped"} and d["work"] == {"status": "ok"} and d["schedule"] is None, d

# «Остановить»: у фонового агента — его прогон, у чат-агента прогона нет — ход живого процесса.
import flows  # noqa: E402

threads.get = lambda i: asyncio.sleep(0, {"id": i, "agent": "bg" if i == 1 else "main"})
flows.stop, web.live.interrupt = lambda a: a == "bg", lambda i: asyncio.sleep(0, i == 2)
for i, ok in (1, True), (2, True), (3, False):
    r = asyncio.run(web.stop(make_mocked_request("POST", f"/api/threads/{i}/stop", match_info={"id": str(i)})))
    assert json.loads(r.body) == {"ok": ok}, i

# Имя разговора: вопрос и ответ уходят в Haiku, пишется только в пустое; сбой модели круг не роняет.
from aiohttp.test_utils import TestServer  # noqa: E402

SQL, ASKED, CODE = [], [], [200]


async def name_q(sql, *a):
    SQL.append((sql, a))
    return [{"id": 7, "agent": "a", "session": "s7"}] if sql.startswith("SELECT") else [{"id": 7}] if a[-1] == 7 else []


async def haiku(req):
    ASKED.append((await req.json())["messages"][0]["content"])
    return aw.json_response({"content": [{"type": "text", "text": "«Как дела».\n"}]}, status=CODE[0])


async def names():
    app = aw.Application()
    app.router.add_post("/v1/messages", haiku)
    async with TestServer(app) as srv:
        agents.access = lambda n: {"kind": "key", "key": "k", "url": str(srv.make_url("")).rstrip("/"), "host": None}
        await web.name_chats()
        CODE[0] = 500
        await web.name_chats()

actions.q = name_q
agents.configs = lambda: {"a": {"main": True, "resident": False, "access": None}, "b": {"main": False, "resident": False}}
asyncio.run(names())
assert "Человек: как дела\nвторая" in ASKED[0] and "Агент: хорошо" in ASKED[0] and SQL[0][1] == (["a"],), (ASKED, SQL)
ups = [x for x in SQL if x[0].startswith("UPDATE")]
assert len(ASKED) == 2 and len(ups) == 1 and ups[0][1] == ("Как дела", 7) and "title IS NULL" in ups[0][0], ups


def ren(tid, title):
    web.body = lambda req: asyncio.sleep(0, {"title": title})
    return asyncio.run(web.rename(make_mocked_request("POST", "/", match_info={"id": tid})))


assert ren("7", "  Моё ").status == 200 and SQL[-1][1] == ("Моё", 7)
assert ren("7", " ").status == 200 and SQL[-1][1] == (None, 7)
try:
    ren("8", "x")
    raise AssertionError("чужой id")
except aw.HTTPNotFound:
    pass

# Вкладку закрыли: поток тихо кончается, ошибки в логе сервера нет.
LOGS, N = [], []
logging.getLogger("aiohttp.server").addHandler(types.SimpleNamespace(level=0, handle=LOGS.append))
schedules.failing = schedules.today = flows.waiting = lambda: asyncio.sleep(0, {})
agents.index, agents.workspaces, web.thread_rows = dict, list, lambda *a: asyncio.sleep(0, [])
agents.models = lambda: asyncio.sleep(0, N.append(1) or len(N))  # меняется каждый круг — есть что писать


async def closed_tab():
    app = aw.Application()
    app.router.add_get("/", web.stream)
    runner = aw.AppRunner(app)  # как в web.start: TestServer сам отменяет обработчик при обрыве
    await runner.setup()
    await aw.TCPSite(runner, "127.0.0.1", 0).start()
    async with web.aiohttp.ClientSession() as s, s.get("http://127.0.0.1:%s/" % runner.addresses[0][1]) as r:
        assert (await r.content.readline()) == b"event: list\n"
    await asyncio.sleep(2.5)
    n = len(N)
    await asyncio.sleep(1.2)
    await runner.cleanup()
    assert len(N) == n and not LOGS, (n, N, LOGS)

asyncio.run(closed_tab())
print("ok")
