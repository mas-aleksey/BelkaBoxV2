"""Панель через HTTP: лента и имена разговоров из журналов claude, файлы и их правка, воркспейсы, вложения, доступ."""

import asyncio
import json
import os
import shutil
import socket

import aiohttp

import box
from box import NAMING, WS, Tab, agent, api, idle, until, write

import actions
import agents
import threads
import web

ROOT = WS / "w/workspace"
STATE = ROOT / "staff/states/a"
AGENT = agent("w", "a", 'permissions: {notes: {read: [purchases]}}\ntrigger: {cron: "0 9 1 1 *"}\n', "промпт",
              "import pathlib; print(pathlib.Path('/state/new').read_text(), end='')")
write("w/workspace.yaml", "title: W\nnotes: {read: [purchases]}\nmain: {}\n")
write("w/workspace/files/brief.md", "бриф")
write("w/workspace/repos/r/f", "")  # поля repos у агента нет: в его файлах не видно
write("w/workspace/.env", "K=v\n")
for f, text in {"purchases/x.md": "покупка", "family/secret.md": "нельзя"}.items():
    (box.NOTES / f).parent.mkdir(parents=True, exist_ok=True)
    (box.NOTES / f).write_text(text)
write("w/workspace/staff/states/a/lessons.md", "урок")
(STATE / "out").symlink_to(box.NOTES / "family")


def user(content, **kw):
    return {"type": "user", "message": {"content": content}, **kw}


def answer(text="", **result):
    """Ответ агента: текст, под ним JSON-итог, если он есть."""
    text += "\n\n" * bool(text and result) + (json.dumps({"status": "ok", "message": "", "summary": "", **result}, ensure_ascii=False) if result else "")
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def journal(session, *lines, of="a"):
    """Журнал, какой пишет claude."""
    d = ROOT / ("staff/claude" if of == "w" else "staff/states/a/.claude") / "projects/-x"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{session}.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    return d / f"{session}.jsonl"


def records():
    """Запись журнала → строки ленты."""
    said = lambda text: web.items(answer(text))[0]["text"]
    assert said('Ответ.\n\n{"status": "ok", "message": "", "summary": "s"}') == "Ответ."
    assert said('{"status": "ok", "message": "м", "summary": "s"}') == "м" and said("просто текст") == "просто текст"
    # Служебные записи claude: волна (line), «↳» (note) или команда человека; пометка и эхо /model — мимо.
    line = lambda text, **k: [(x["role"], x["text"]) for x in web.items(user(text, **k))]
    assert line("<local-command-stdout>Set model to `claude-opus-5-6`</local-command-stdout>") == [("line", "модель: claude-opus-5-6")]
    assert line("<local-command-caveat>…", isMeta=True) == line("<command-name>/model</command-name>") == []
    assert line("привет") == [("user", "привет")] and line("<b>привет</b>") == [("user", "<b>привет</b>")]
    assert line("Кратко: было…", isCompactSummary=True) == [("line", "разговор сжат")]
    assert line([{"type": "text", "text": "[Request interrupted by user for tool use]"}]) == [("line", "остановлено")]
    assert line([{"type": "text", "text": "Base directory for this skill: /opt/box/x/box-dev\n\n# Т"}], isMeta=True) == [("note", "скилл box-dev")]
    assert line("[Image: original 1320x2682, displayed at 984x2000.]", isMeta=True) == [("note", "картинка 1320×2682")]
    assert line("новая запись", isMeta=True) == [("note", "новая запись")]
    assert line("<command-name>/compact</command-name>\n<command-args></command-args>") == [("user", "/compact")]
    task = "<task-notification>\n<status>%s</status>\n<summary>сборка</summary>\n</task-notification>"
    assert [line(task % s)[0] for s in ("completed", "stopped", "failed")] == [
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


async def feed():
    f = journal("s1", user("привет" + actions.TOLD + "#1 — отклонено" + agents.RESULT),
                {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "хм"},
                                                              {"type": "tool_use", "name": "read_message", "input": {"uid": 1}}]}},
                user([{"type": "tool_result", "content": "письмо"}]),
                answer(message="📦 DPD — посылка", summary="1 письмо"))
    tab = Tab(await threads.save(None, "a", 0, "s1", "ok"))
    lines = lambda: [(x["role"], x["text"]) for x in tab.feed]
    want = [("prompt", "привет"), ("tool", '{"uid": 1}'), ("result", "письмо"), ("agent", "📦 DPD — посылка")]
    await until(lambda: lines() == want)
    # Открытому разговору приходит только новое; недописанная строка ждёт конца.
    with f.open("a") as h:
        h.write(json.dumps(user("ещё"), ensure_ascii=False) + '\n{"type": "assi')
    await until(lambda: lines() == want + [("user", "ещё")])
    with f.open("a") as h:
        h.write('stant", "message": {"content": [{"type": "text", "text": "ок"}]}}\n')
    await until(lambda: lines() == want + [("user", "ещё"), ("agent", "ок")])
    # Первое сообщение с текстом человека: промпт отдельно, текст — его репликой.
    journal("s2", user("ПРОМПТ\n\nСообщение человека:\nкупи"))
    tab = Tab(await threads.save(None, "a", 0, "s2", "ok"))
    await until(lambda: lines() == [("prompt", "ПРОМПТ"), ("user", "купи")])


async def titles():
    # Имя в списке: title итога, просьба человека, первая строка итога; прогон идёт — просьба.
    asked, plan = user("П\n\nСообщение человека:\nвозьми тикет\nсрочно" + agents.RESULT), user("П\n\nНовое по проверке preflight:\n{}")
    done = answer("Взял", title="ABC-7: MR открыт", message="Взял", summary="с")
    cases = [([asked], "ok", "возьми тикет"), ([asked, done], "running", "возьми тикет"), ([asked, done], "ok", "ABC-7: MR открыт"),
             ([plan], "running", "прогон идёт"), ([plan], "ok", "по расписанию"),
             ([plan, answer("думаю", summary="письмо исходящее\nвторая")], "ok", "письмо исходящее"),
             ([plan, answer(message="📦 DPD — посылка", summary="1")], "ok", "📦 DPD — посылка")]
    want = {}
    for i, (lines, status, title) in enumerate(cases):
        journal(f"t{i}", *lines)
        want[await threads.save(None, "a", 0, f"t{i}", status)] = title
    want[await threads.save(None, "a", 0, None, "error", "Контейнер не поднялся\nподробности")] = "Контейнер не поднялся"
    tab = Tab()
    names = lambda: {t["id"]: t["title"] for t in tab.list["threads"]}
    await until(lambda: tab.list and want.items() <= names().items())

    # Разговор с главным: сначала первая строка, потом имя от Haiku — только в пустое; сбой модели — в другой раз.
    journal("m", user("как дела\nвторая"), answer("хорошо"), of="w")
    tid = await threads.save(None, "w", 0, "m", "ok")
    await until(lambda: names().get(tid) == "как дела")
    NAMING["name"] = ""
    await web.name_chats()
    NAMING["name"] = "«Как дела».\n"
    await web.name_chats()
    await web.name_chats()
    await until(lambda: names()[tid] == "Как дела")
    assert len(NAMING["asked"]) == 2 and "Человек: как дела\nвторая" in NAMING["asked"][0] and "Агент: хорошо" in NAMING["asked"][0], NAMING
    # Имя от человека; пустое — снова придумает Haiku.
    await api("POST", f"/api/threads/{tid}/title", json={"title": "  Моё "})
    await web.name_chats()
    await until(lambda: names()[tid] == "Моё")
    await api("POST", f"/api/threads/{tid}/title", json={"title": " "})
    await until(lambda: names()[tid] == "как дела")
    await api("POST", "/api/threads/999/title", 404, json={"title": "x"})

    # Задача: ключ и фраза — в списке, имя из итога не затирает имя от человека. Ждущая видна и за пределами последних 200.
    await api("POST", f"/api/threads/{tid}/title", json={"title": "Моё"})
    await threads.save(tid, "w", 0, None, "waiting", None, "K-1", "ждёт апрува", "Другое", "2030-01-15")
    await actions.q("UPDATE threads SET updated_at = now() - interval '99 days' WHERE id = %s", tid)
    await actions.q("INSERT INTO threads (agent, thread_id, status) SELECT 'a', 0, 'ok' FROM generate_series(1, 200)")
    row = lambda: next((t for t in tab.list["threads"] if t["id"] == tid), {})
    await until(lambda: (row().get("status"), row().get("key"), row().get("note"), row().get("due"), row().get("title")) == ("waiting", "K-1", "ждёт апрува", "2030-01-15", "Моё"))
    await asyncio.sleep(1.5)
    assert row(), "ждущая задача пропала из списка"
    # Архив: ждущий туда не уходит, новый ход возвращает; разговор главного виден и за пределами 200.
    move = lambda on, code=200: api("POST", f"/api/threads/{tid}/archive", code, json={"on": on})
    await move(True, 409)
    await actions.q("UPDATE threads SET status = 'ok' WHERE id = %s", tid)
    await until(lambda: row().get("status") == "ok")
    for on in (True, False, True):
        await move(on)
        await until(lambda: row().get("archived") == on)
    await threads.save(tid, "w", 0, None, "running")
    assert not (await threads.get(tid))["archived"]
    await actions.q("DELETE FROM threads WHERE session IS NULL AND error IS NULL")

    # «✓» — в готовые; удаление — вместе с журналом, но не с нерешённой карточкой.
    for status in ("need_human", "waiting", "error"):
        await threads.save(tid, "w", 0, None, status)
        await api("POST", f"/api/threads/{tid}/done", json={})
        assert (await threads.get(tid))["status"] == "ok"
    f = ROOT / "staff/claude/projects/-x/m.jsonl"
    card = (await actions.q("INSERT INTO pending_actions (agent, session, tool, summary, payload, status) "
                            "VALUES ('w', 'm', 'send_mail', 's', '{}', 'pending') RETURNING id"))[0]["id"]
    await api("DELETE", f"/api/threads/{tid}", 409)
    assert f.exists()
    await actions.q("UPDATE pending_actions SET status = 'rejected' WHERE id = %s", card)
    await api("DELETE", f"/api/threads/{tid}")
    assert not f.exists() and not await threads.get(tid)
    await until(lambda: tid not in names())


async def files():
    listing = lambda who, q="": api("GET", f"/api/files/{who}{q}")
    read = lambda path, status=200, who="file/a": api("GET", f"/api/{who}", status, params={"path": path})
    # Агент: свои папки, files/ воркспейса и разрешённые заметки; скрытое чужое, выход из корня и симлинк наружу — нет.
    got = [(f["path"], f.get("ro")) for f in await listing("a") if "/.claude" not in f["path"]]
    assert got == [("/CLAUDE.md", False), ("/agent", False), ("/agent/PROMPT.md", None), ("/agent/agent.yaml", None),
                   ("/agent/preflight.py", None), ("/state", False), ("/state/lessons.md", None), ("/workspace/files", False),
                   ("/workspace/files/brief.md", None), ("/personal/purchases", True), ("/personal/purchases/x.md", None)], got
    assert await read("/state/lessons.md") == "урок"
    for path in ("/state/../../etc/passwd", "/personal/purchases/../family/secret.md", "/state/out/secret.md",
                 "/personal/family/secret.md", "/etc/passwd"):
        await read(path, 404)
    # Главный: весь /workspace, вглубь — только раскрытые папки.
    paths = [f["path"] for f in await listing("w")]
    assert {"/workspace/.env", "/workspace/files"} <= set(paths), paths
    assert "workspace.yaml" not in paths and "/workspace/files/brief.md" not in paths, paths
    paths = [f["path"] for f in await listing("w", "?open=/workspace/files&open=/workspace/gone&open=/workspace/../..")]
    assert "/workspace/files/brief.md" in paths and not any(".." in p for p in paths), paths
    ws = "workspaces/w/file"
    assert [await read(p, who=ws) for p in ("/workspace/.env", "workspace.yaml")] == ["K=v\n", "title: W\nnotes: {read: [purchases]}\nmain: {}\n"]
    await read("/workspace/../workspace.yaml", 404, ws)
    await read("/workspace/w/workspace.yaml", 404, "workspaces/%2E%2E/file")


async def head(path, who="file/a", **q):
    async with aiohttp.ClientSession() as s, s.get(f"{box.PANEL}/api/{who}", params={"path": path, **q}) as r:
        return r.headers


async def editing():
    op = lambda status=200, who="file/a", **b: api("POST", f"/api/{who}", status, json=b)
    brief = "/workspace/files/brief.md"
    await op(409, op="save", path=brief, text="новый", version="0-0")
    assert (ROOT / "files/brief.md").read_text() == "бриф"
    await op(op="save", path=brief, text="новый", version=(await head(brief))["X-Version"])
    assert (ROOT / "files/brief.md").read_text() == "новый"
    await op(403, op="save", path="/personal/purchases/x.md", text="x")
    await op(op="new", path="/agent/.env")
    await op(op="mkdir", path="/workspace/files/d")
    await op(op="new", path="/workspace/files/d/n.md")
    await op(409, op="new", path="/workspace/files/d/n.md")
    await op(op="save", path="/CLAUDE.md", text="всем")
    assert (AGENT / ".env").exists() and (ROOT / "CLAUDE.md").read_text() == "всем"
    await op(400, op="rm", path="/workspace/files")  # корень не удалить
    await op(op="rm", path="/workspace/files/d")
    await op(404, op="new", path="/workspace/files/../x")
    assert not (ROOT / "files/d").exists() and (ROOT / "files").exists()
    # Кривые настройки не принимаются: файл прежний, причина — человеку.
    f = AGENT / "agent.yaml"
    was, v = f.read_text(), (await head("/agent/agent.yaml"))["X-Version"]
    assert "limits" in (await op(400, op="save", path="/agent/agent.yaml", text="limits: {x: 0}\n", version=v))["note"]
    assert f.read_text() == was
    f, ws = WS / "w/workspace.yaml", "workspaces/w/file"
    was = f.read_text()
    for text, why in (("defaults: x\n", "defaults"), ("main: {limits: {x: 0}}\n", "limits")):
        v = (await head("workspace.yaml", ws))["X-Version"]
        assert why in (await op(400, ws, op="save", path="workspace.yaml", text=text, version=v))["note"]
        assert f.read_text() == was
    # html из файлов агента не исполнит скрипт на странице панели.
    (ROOT / "files/p.html").write_text("<script>")
    assert (await head("/workspace/files/p.html", raw="1"))["Content-Security-Policy"] == "sandbox"

    # Вложение — в files/uploads/, имя без пути; без своего заголовка — отказ.
    def form():
        d = aiohttp.FormData()
        d.add_field("file", b"png", filename="../a.png")
        return d
    path = (await api("POST", "/api/upload?agent=a", data=form(), headers={"X-Upload": "1"}))["path"]
    assert path.startswith("/workspace/files/uploads/") and path.endswith("-a.png"), path
    assert (ROOT / path.removeprefix("/workspace/")).read_bytes() == b"png"
    await api("POST", "/api/upload?agent=a", 403, data=form())


async def workspaces():
    # «+»: имя папки — из названия, занятое — с номером; новый воркспейс сразу в списке, его главный отвечает.
    made = [(await api("POST", "/api/workspaces", json={"title": t, "icon": ""}))["ws"]
            for t in ("Поездки: лето", "Поездки: лето", "../x", "🏝", "Объезд " * 9)]
    assert made == ["poezdki-leto", "poezdki-leto-2", "x", "ws", "obezd-obezd-obezd-obezd-obez"], made
    d = agents.root(made[0])
    (d / "x").mkdir()
    assert (d / "x").stat().st_mode & 0o070 == 0o070 and d.stat().st_uid == 1000  # пишут и человек, и агент
    tab = Tab()
    await until(lambda: tab.list and tab.list["workspaces"][made[0]]["title"] == "Поездки: лето")
    tid = (await api("POST", "/api/send", json={"agent": made[0], "text": "привет"}))["thread"]
    tab = Tab(tid)
    await until(lambda: [x["text"] for x in tab.feed] == ["привет", "ответ"])
    for m in made:
        shutil.rmtree(WS / m)
    # Карточка: кривой файл — ошибка в ней же, а не отказ; панель и список при этом живы.
    f = WS / "w/workspace.yaml"
    was = f.read_text()
    assert await api("GET", "/api/workspaces/w") == {"title": "W", "icon": "W", "mail": [], "chat": box.GROUP, "browser": False}
    f.write_text("defaults: x\n")
    assert "defaults" in (await api("GET", "/api/workspaces/w"))["error"]
    tab = Tab()
    await until(lambda: tab.list and "defaults" in tab.list["workspaces"]["w"]["error"])
    f.write_text(was)


async def passport():
    # Карточка агента: последний запуск — любой, последний с работой — отдельно.
    for n, new in enumerate(("письмо", "")):
        (STATE / "new").write_text(new)
        await api("POST", "/api/schedules/agent-a", json={"action": "run"})

        async def ran():
            return len(await actions.q("SELECT id FROM runs WHERE name = 'agent-a'")) == n + 1
        await until(ran)
        await idle()
    d = await api("GET", "/api/agents/a")
    assert (d["last"]["status"], d["work"]["status"]) == ("skipped", "ok") and d["schedule"]["status"] and d["cron"], d
    await api("GET", "/api/agents/nobody", 404)


async def strangers():
    # Панель без своего логина: соседний контейнер по сети — отказ; чужой сайт не отправит форму.
    ip = socket.gethostbyname(socket.gethostname())
    async with aiohttp.ClientSession() as s, s.get(box.PANEL.replace("127.0.0.1", ip) + "/api/schedules") as r:
        assert r.status == 403
    await api("POST", "/api/send", 415, data="agent=w&text=x", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert "<html" in await api("GET", "/")


async def test():
    box.model = lambda req: "ответ"
    records()
    await box.start()
    for part in (feed, titles, files, editing, workspaces, passport, strangers):
        await part()
        print(part.__name__, flush=True)

box.run(test)
