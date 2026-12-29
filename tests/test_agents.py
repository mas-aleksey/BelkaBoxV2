"""Прогон агента без Incus и без модели: python3 tests/test_agents.py.

Фейковый Incus отвечает на exec по сценарию и записывает, что запускалось и убито ли.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
tmp = Path(tempfile.mkdtemp())
os.environ.update(WORKSPACES_DIR=str(tmp / "ws"), ANTHROPIC_API_KEY="k",
                  POOL_RELAY="https://pool.example:8445",
                  ACCESS_OTHER_URL="https://pool.example:8443", ACCESS_OTHER_KEY="ko")
import agents  # noqa: E402

agents.RESIDENT = True  # claude в образе коробки
agents.SKILLS = Path(__file__).parent.parent / "skills"  # в образе — /opt/box/.claude/skills

calls, killed, timeouts = [], [], []
CLOSED = []  # непустой — лимит доступа исчерпан
agents.limits = lambda acc: asyncio.sleep(0, CLOSED[0] if CLOSED else {"status": "allowed", "windows": []})
ACC = agents.access(None)
agents.REREAD = float("inf")  # каталог моделей — в сеть
os.chown = lambda *a: None


cmds: list = []
cwds: list = []
disks: list = []
nets: list = []
images: list = []
skilled: list = []  # скиллы коробки, доставленные в контейнер


class FakeIncus:
    script: list = []

    async def create(self, agent, memory, files, disk={}, network=None, image="agent-base"):
        assert b"pool.example" in files.pop("/etc/hosts")
        skilled.append(sorted({f.split("/")[5] for f in files if f.startswith("/opt/box/.claude/skills/")}))
        assert len(files) == sum(f.startswith("/opt/box/.claude/skills/") for f in files), files
        disks.append(disk)
        nets.append(network)
        images.append(image)
        return "run-x"

    async def exec(self, name, cmd, env, timeout, cwd, stdin=""):
        calls.append(cmd[0])
        cwds.append(cwd)
        if cmd[0] == "claude":
            cmds.append(cmd)
            assert stdin.endswith(agents.RESULT) and agents.RESULT not in cmd  # в argv длинный запрос не влезет
            mcp = json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"]["box"]
            token = mcp["headers"]["Authorization"].removeprefix("Bearer ")
            assert token == env["MCP_TOKEN"] and token in agents.gateway.RUNS
            agents.gateway.RUNS[token]["actions"] = [5]  # как после actions.propose
        timeouts.append(timeout)
        r = self.script.pop(0)
        if r == "timeout":
            raise TimeoutError
        return await r(env) if callable(r) else r

    async def kill(self, name):
        killed.append(name)

    async def close(self):
        pass


sys.modules["incus"] = types.SimpleNamespace(Incus=FakeIncus)


def agent(name, yaml, preflight=True, ws="w"):
    w = tmp / "ws" / ws
    if not (w / "workspace.yaml").exists():
        w.mkdir(parents=True)
        (w / "workspace.yaml").write_text("mail: [gmail]\n" if ws == "w" else "access: other\n")
    d = w / "workspace/staff/agents" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent.yaml").write_text(yaml)
    (d / "PROMPT.md").write_text("p")
    if preflight:
        (d / "preflight.py").write_text("print()")


begun: list = []  # с какой сессией разговор показан в панели и что к этому моменту запускалось


async def begin(session):
    begun.append((session, list(calls)))


def case(script, prompt=None):
    calls.clear(), killed.clear(), begun.clear()
    FakeIncus.script = list(script)
    return asyncio.run(agents.run("a", prompt, None, begin=begin))


agent("a", "limits: {max_turns: 3, timeout_sec: 5}\n")
ok = json.dumps({"session_id": "s1", "subtype": "success",
                 "result": 'готово\n{"status": "ok", "message": "м", "summary": "с"}'})

# Лимит исчерпан: прогон по триггеру не создаёт контейнер и не трогает preflight; ответ человеку идёт.
CLOSED.append({"status": "rejected", "windows": [], "reset": int(time.time()) + 600, "message": "Все подписки пула исчерпаны"})
r = case([])
assert r["skipped"] and r["closed"] == "Все подписки пула исчерпаны" and 590 < r["retry"] <= 600 and calls == [], r
CLOSED.clear()
# Пустой preflight — модель не запускается, контейнер убран.
assert case([(0, "\n", "")])["skipped"] and calls == ["python3"] and killed == ["run-x"] and not begun
# Есть работа — preflight, потом claude; итог из последней строки.
r = case([(0, "новое", ""), (0, ok, "")])
assert calls == ["python3", "claude"] and r == {"status": "ok", "message": "м", "summary": "с", "tags": [],
                                                "session": "s1", "actions": [5]}, r
# Метки итога — список коротких строк; не список — нет меток.
assert agents.parse('{"status": "ok", "message": "", "tags": ["апрув", 1]}')["tags"] == ["апрув", "1"]
assert agents.parse('{"status": "ok", "message": "", "tags": "апрув"}')["tags"] == []
# Упавший preflight — пропуск без модели, ошибка в итоге для лога.
r = case([(1, "", "Traceback")])
assert r["skipped"] and "Traceback" in r["err"] and calls == ["python3"]
# Лимит ходов.
r = case([(0, "x", ""), (0, json.dumps({"session_id": "s1", "subtype": "error_max_turns"}), "")])
assert "(max_turns 3)" in r["message"] and killed == ["run-x"], r
# Таймаут — контейнер всё равно убит.
r = case([(0, "x", ""), "timeout"])
assert "(timeout_sec 5)" in r["message"] and killed == ["run-x"], r
# Разговор при этом не потерян: номер задан до старта, «продолжай» возобновит его же.
assert r["session"] and cmds[-1][-2:] == ["--session-id", r["session"]], r
assert begun == [(r["session"], ["python3"])], begun  # разговор виден до старта модели, но после preflight
FakeIncus.script = ["timeout"]
assert asyncio.run(agents.run("a", "продолжай", "s1"))["session"] == "s1" and cmds[-1][-2:] == ["--resume", "s1"]
# Курсор preflight (*.next): удачный прогон принимает, упавший и 429 выбрасывают, ответ человека не трогает.
cur = tmp / "ws/w/workspace/staff/states/a/cursor.json"


def preflight(out):
    async def f(env):
        cur.with_suffix(".json.next").write_text("new")
        return 0, out, ""
    return f


api = json.dumps({"session_id": "s1", "is_error": True, "result": "API Error: Request rejected (429)"})
assert agents.outcome(json.loads(api), {})["summary"] == "API" and not agents.outcome(json.loads(api), {})["limited"]  # без кода — не повторяем
assert agents.outcome({**json.loads(api), "api_error_status": 429}, {})["limited"]
assert not agents.outcome({**json.loads(api), "api_error_status": 401}, {})["limited"]
job = preflight("письмо")
for script, want, status in ([job, (0, ok, "")], "new", "ok"), ([job, (0, api, "")], "old", "error"), \
        ([job, "timeout"], "old", "error"), ([preflight("")], "new", None):  # пустой preflight — работы нет, курсор принят
    cur.write_text("old")
    r = case(script)
    assert cur.read_text() == want and not cur.with_suffix(".json.next").exists() and r.get("status") == status, (want, r)
cur.with_suffix(".json.next").write_text("stale")
case([(0, "", "")])  # прогон по триггеру: старый .next выброшен до preflight, а не принят
assert cur.read_text() == "new" and not cur.with_suffix(".json.next").exists()
cur.with_suffix(".json.next").write_text("stale")
case([(0, json.dumps({"session_id": "s1", "result": "x"}), "")], prompt="ответ")
assert cur.with_suffix(".json.next").read_text() == "stale"
cur.with_suffix(".json.next").unlink()
# Ответ в теме — без preflight, текст без JSON целиком.
r = case([(0, json.dumps({"session_id": "s1", "result": "просто текст"}), "")], prompt="ответ")
assert calls == ["claude"] and r["message"] == "просто текст", r
# Кривые лимиты отвергаются до запуска.
yml = tmp / "ws/w/workspace/staff/agents/a/agent.yaml"
yml.write_text("limits: {max_turns: 0}\n")
try:
    agents.load("a"); raise AssertionError("limits")
except ValueError:
    pass
for y, t in ("title: Мой агент\n", "Мой агент"), ('title: ""\n', "named"), ("", "named"):  # имя в панели
    agent("named", y)
    assert agents.load("named")["title"] == t, y
shutil.rmtree(tmp / "ws/w/workspace/staff/agents/named")
for bad in ("retention_days: 0\n", "retention_days: 60\n", "retention_days: x\n"):
    yml.write_text(bad)
    try:
        agents.load("a"); raise AssertionError(bad)
    except ValueError:
        pass
# forget: журнал, каталог сессии и session-env — да; соседняя сессия и memory/ — нет. Агента z
# в индексе нет (папку удалили) — состояние находится по воркспейсам.
c = tmp / "ws/w/workspace/staff/states/z/.claude"
for f in ("projects/-agent/s9.jsonl", "projects/-agent/s9/sub.jsonl", "session-env/s9/x",
          "projects/-agent/s8.jsonl", "projects/-agent/memory/m.md"):
    (c / f).parent.mkdir(parents=True, exist_ok=True); (c / f).write_text("")
os.utime(c / "projects/-agent/s8.jsonl", (time.time() - 2 * 86400,) * 2)
assert agents.stale("z", 1) == {"s8"} and agents.stale("z", 3) == set()  # s9 свежий, файлы подагентов — не сессии
agents.forget("z", "s9"); agents.forget("z", None)
assert sorted(str(f.relative_to(c)) for f in c.rglob("*") if f.is_file()) == [
    "projects/-agent/memory/m.md", "projects/-agent/s8.jsonl"], list(c.rglob("*"))
assert not (c / "session-env/s9").exists()

agent("a", "")
# Модель и effort из панели — поверх agent.yaml; без них effort не передаётся.
FakeIncus.script = [(0, ok, ""), (0, ok, "")]
asyncio.run(agents.run("a", "вопрос", None, opts={"model": "opus", "effort": "high"}))
asyncio.run(agents.run("a", "вопрос", None))
flag = lambda c, f: c[c.index(f) + 1] if f in c else None
assert [(flag(c, "--model"), flag(c, "--effort")) for c in cmds[-2:]] == [("opus", "high"), ("haiku", None)], cmds[-2:]
assert json.loads(flag(cmds[-1], "--settings")) == {"cleanupPeriodDays": agents.CLAUDE_KEEP}  # claude не чистит раньше нас
assert not agents.gateway.RUNS  # все токены отозваны

# Диски LXC: код только на чтение, состояние на запись — из папки воркспейса; files/ воркспейса —
# /workspace/files только на чтение, его CLAUDE.md — в системный промпт.
(tmp / "ws/w/workspace/files").mkdir()
(tmp / "ws/w/workspace/CLAUDE.md").write_text("Заказчик — W.\n")
FakeIncus.script = [(0, ok, "")]
asyncio.run(agents.run("a", "вопрос", None))
assert disks[-1] == {"/agent": ("workspaces/w/workspace/staff/agents/a", True), "/state": ("workspaces/w/workspace/staff/states/a", False),
                     "/workspace/files": ("workspaces/w/workspace/files", True)}, disks[-1]
assert flag(cmds[-1], "--append-system-prompt") == "Заказчик — W."
# .env воркспейса и агента — в окружение агента; агент поверх воркспейса, служебное поверх всех.
(tmp / "ws/w/workspace/.env").write_text("# c\nA=ws\nB='ws'\nMCP_URL=x\n")
(tmp / "ws/w/workspace/staff/agents/a/.env").write_text("export B=\"agent\"\n")
seen = []


async def grab(env):
    seen.append(env)
    return 0, ok, ""


FakeIncus.script = [grab]
asyncio.run(agents.run("a", "вопрос", None))
assert (seen[0]["A"], seen[0]["B"], seen[0]["MCP_URL"] != "x") == ("ws", "agent", True), seen
(tmp / "ws/w/workspace/.env").unlink()
(tmp / "ws/w/workspace/staff/agents/a/.env").unlink()


def bad_yaml(text, what, ws="w"):
    agent("q", text, ws=ws)
    try:
        agents.load("q")
        raise AssertionError(text)
    except ValueError as e:
        assert what in str(e), e
    finally:
        shutil.rmtree(tmp / "ws" / ws / "workspace/staff/agents/q")


# Агент не шире воркспейса: ящики, триггер, заметки; ключ пула — только у воркспейса.
agents.notes.ROOT = tmp / "personal"
(tmp / "personal/purchases").mkdir(parents=True)
bad_yaml("trigger: {mail: [gmail]}\n", "trigger.mail", ws="t")  # у t ящиков нет
bad_yaml("permissions: {mail: {accounts: [mailru]}}\n", "permissions.mail.accounts")
bad_yaml("permissions: {notes: {read: [purchases/*]}}\n", "permissions.notes.read")  # у w заметок нет
for k in ("access: x\n", "main: true\n", "admin: true\n", "resident: true\n", "network: x\n"):
    bad_yaml(k, "workspace.yaml")
(tmp / "ws/w/workspace.yaml").write_text("network: [a]\n")
bad_yaml("", "network — имя моста")
(tmp / "ws/w/workspace.yaml").write_text("mail: [gmail]\n")
(tmp / "ws/x").mkdir()
(tmp / "ws/x/workspace.yaml").write_text("network: incusbr-p9\n")
(tmp / "ws/w/workspace.yaml").write_text("network: incusbr-p9\n")
bad_yaml("", "мост incusbr-p9 уже у x")  # один мост — один воркспейс
shutil.rmtree(tmp / "ws/x")
(tmp / "ws/w/workspace.yaml").write_text("mail: [gmail]\nnotes: {read: [purchases/*]}\ndefaults: {model: sonnet}\nicon: 7\n")
assert agents.workspace("w")["icon"] == "7"
bad_yaml('permissions: {notes: {read: ["*"]}}\n', "permissions.notes.read")  # весь клон шире purchases/
agent("q", "trigger: {mail: [gmail]}\npermissions: {notes: {read: [purchases/*]}}\n")
q = agents.load("q")
assert q["mail"] == ["gmail"] and q["notes"] == ["purchases"] and q["model"] == "sonnet" and q["access"] is None
shutil.rmtree(tmp / "ws/w/workspace/staff/agents/q")
(tmp / "ws/adm").mkdir()
# Главный — сам воркспейс: имя = id, настройки — main: в workspace.yaml, история — staff/claude.
(tmp / "ws/adm/workspace.yaml").write_text("access: other\nmain: {permissions: {mail: {accounts: [mailru]}}}\nadmin: true\n")
assert agents.workspace("adm")["icon"] == "A"  # не задана — первая буква названия
q = agents.load("adm")
assert q["access"] == "other" and q["resident"] and q["main"] and q["prompt"] == "", q
assert q["state"] == tmp / "ws/adm/workspace/staff/claude" and agents.claude_dir("adm") == q["state"], q["state"]
assert agents.plan(q, ACC, "t")["cwd"] == "/workspace"
assert q["network"] is None and agents.plan(q, ACC, "t")["network"] is None  # нет ключа — общий мост
assert list(agents.plan(q, ACC, "t")["files"]) == ["/etc/hosts"]  # ассистенту все скиллы — из его образа
assert "--add-dir" in agents.plan(q, ACC, "t")["flags"]
# В образе коробки нет claude: личка его же, а сам он в LXC, как главный любого воркспейса.
agents.RESIDENT = False
bad = tmp / "ws/adm/workspace.yaml"
try:
    agents.load("adm")
    raise AssertionError("ящик шире воркспейса прошёл")
except ValueError as e:
    assert "permissions.mail.accounts" in str(e), e
bad.write_text("main: {}\nadmin: true\n")
q = agents.load("adm")
assert q["dm"] and not q["resident"] and list(agents.plan(q, ACC, "t")["disks"]) == ["/workspace"], q
agents.RESIDENT = True
assert agents.load("adm")["dm"] and agents.load("adm")["resident"]
# Имя главного фоновому не взять.
agent("adm", "", ws="w")
assert agents.index()["adm"] == "adm" and "adm" in agents.configs()  # фоновый пропущен, коробка жива
shutil.rmtree(tmp / "ws/w/workspace/staff/agents/adm")
shutil.rmtree(tmp / "ws/adm")
# Потолок: префикс pre*, без `..` и без глобов шире шаблона воркспейса.
assert agents.within(["purchases/x/*", "purchases/*"], ["purchases/*"]) and agents.within(["gmail"], ["gmail"])
assert not agents.within(["purchases/../*"], ["purchases/*"]) and not agents.within(["p*"], ["p?"])
assert not agents.within(["*"], ["purchases/*"]) and agents.within(["family/*"], ["*"])

# Главный агент воркспейса t (main в workspace.yaml): весь /workspace на запись. Обычный — files/ на чтение,
# repos/ по repos:, ws_runs ему не виден.
import logging  # noqa: E402

import schedules  # noqa: E402

aud, seen = [], []
agents.gateway.audit.addHandler(type("H", (logging.Handler,), {"emit": lambda self, r: aud.append(r.getMessage())})())
agents.gateway.audit.setLevel(logging.INFO)
agent("boss", "", preflight=False, ws="t")  # создаёт workspace.yaml и папки t; сам boss не нужен
shutil.rmtree(tmp / "ws/t/workspace/staff/agents/boss")
MAIN = 'access: other\nmain: {permissions: {agents: {can_ask: ["*"]}}}\n'
(tmp / "ws/t/workspace.yaml").write_text(MAIN + "network: incusbr-p1\n")
(tmp / "ws/t/workspace/repos").mkdir()
(tmp / "ws/t/workspace/files").mkdir()
agent("dev", "repos: ro\n", preflight=False, ws="t")


async def grab(env):
    seen.append({**env, "ctx": dict(agents.gateway.RUNS[env["MCP_TOKEN"]])})
    return 0, ok, ""


for n in ("t", "dev"):
    FakeIncus.script = [grab]
    killed.clear(), cwds.clear()
    asyncio.run(agents.run(n, "x", None))
    seen[-1]["disks"], seen[-1]["killed"], seen[-1]["cwds"] = disks[-1], list(killed), list(cwds)
boss, dev = seen[-2], seen[-1]
# Прогон и у главного — одноразовый контейнер: живой процесс разговора — в live.py.
assert boss["killed"] == dev["killed"] == ["run-x"], (boss["killed"], dev["killed"])
assert nets[-2:] == ["incusbr-p1", "incusbr-p1"], nets  # мост воркспейса — у главного и у фоновых
assert images[-2:] == ["base-t", "base-t"], images  # одна заготовка на воркспейс
# Скилл коробки — только главному.
assert skilled[-2:] == [["box-workspace"], []] and all(x == [] for x in skilled[:-2]), skilled
assert cmds[-2][cmds[-2].index("--add-dir") + 1] == "/opt/box" and "--add-dir" not in cmds[-1]
assert boss["disks"]["/workspace"] == ("workspaces/t/workspace", False), boss["disks"]
assert "/agent" not in boss["disks"] and "/state" not in boss["disks"]
assert boss["cwds"] == ["/workspace"] and dev["cwds"] == ["/agent"], (boss["cwds"], dev["cwds"])  # у главного нет preflight
assert boss["CLAUDE_CONFIG_DIR"] == "/workspace/staff/claude" and dev["CLAUDE_CONFIG_DIR"] == "/state/.claude"
assert not any(k.startswith("/workspace/") for k in boss["disks"]), boss["disks"]
assert dev["disks"]["/workspace/repos"] == ("workspaces/t/workspace/repos", True) and "/workspace" not in dev["disks"]
assert dev["disks"]["/workspace/files"] == ("workspaces/t/workspace/files", True), dev["disks"]
assert boss["GIT_CONFIG_VALUE_0"] == "*"
# Доступ к модели: три способа, ключи модели в env агента — только из доступа.
os.environ |= {"ACCESS_SUB_TOKEN": "tok", "ACCESS_DIRECT_KEY": "kd", "ACCESS_BAD_KEY": "x", "ACCESS_BAD_TOKEN": "y"}
assert agents.access("other") == {"kind": "key", "key": "ko", "url": "https://pool.example:8443", "host": "pool.example"}
assert agents.access("sub") == {"kind": "subscription", "token": "tok", "url": agents.API}
assert agents.access("direct") == {"kind": "key", "key": "kd", "url": agents.API, "host": None}
for bad in ("bad", "none"):
    try:
        agents.access(bad); raise AssertionError(bad)
    except ValueError:
        pass
# Имя семейства — самая новая модель каталога; полное имя закрепляет версию; каталог раз в сутки, пул лежит — прежний.
async def newest():
    import aiohttp
    from aiohttp import web as w
    from aiohttp.test_utils import TestServer

    ids, hits, code = ["claude-sonnet-5-6", "claude-opus-5-6", "claude-opus-5-5"], [], 200

    async def listing(req):
        hits.append(1)
        return w.json_response({"data": [{"id": i} for i in ids]}, status=code)

    app = w.Application()
    app.router.add_get("/v1/models", listing)
    async with TestServer(app) as srv:
        agents.REREAD = 0
        real, agents.access = agents.access, lambda name: {"kind": "key", "key": "k", "host": None, "url": str(srv.make_url("")).rstrip("/")}
        got = [await agents.latest(m) for m in ("opus", "claude-opus-5-5", "haiku")]
        assert got == ["claude-opus-5-6", "claude-opus-5-5", "haiku"] and len(hits) == 1, (got, hits)
        ids.insert(0, "claude-opus-5-7")
        assert await agents.latest("opus") == "claude-opus-5-6" and len(hits) == 1
        agents.REREAD, code = 0, 500  # сутки прошли, пул лежит
        assert await agents.latest("opus") == "claude-opus-5-6" and len(hits) == 2
        agents.REREAD, code = 0, 200
        assert await agents.latest("opus") == "claude-opus-5-7" and len(hits) == 3
        agents.access = real


asyncio.run(newest())
(tmp / "ws/t/workspace/.env").write_text("ANTHROPIC_API_KEY=human\nCLAUDE_CODE_OAUTH_TOKEN=human\nMY=1\n")
d = agents.load("dev")
e = agents.plan(d, agents.access("sub"), "t")["env"]
assert e["CLAUDE_CODE_OAUTH_TOKEN"] == "tok" and "ANTHROPIC_API_KEY" not in e and "ANTHROPIC_BASE_URL" not in e and e["MY"] == "1", e
e = agents.plan(d, agents.access("other"), "t")["env"]
assert e["ANTHROPIC_BASE_URL"] == agents.POOL and e["ANTHROPIC_API_KEY"] == "ko" and "CLAUDE_CODE_OAUTH_TOKEN" not in e, e
e = agents.plan({**d, "resident": True}, agents.access("other"), "t")["env"]
assert e["ANTHROPIC_BASE_URL"] == "https://pool.example:8443", e  # resident — к пулу напрямую
e = agents.plan(d, agents.access("direct"), "t")["env"]
assert e["ANTHROPIC_API_KEY"] == "kd" and "ANTHROPIC_BASE_URL" not in e, e
(tmp / "ws/t/workspace/.env").unlink()
assert "ws_runs" in agents.gateway.visible(boss["ctx"]) and "ws_runs" not in agents.gateway.visible(dev["ctx"])
try:
    asyncio.run(agents.gateway.call(dev["ctx"], "tools/call", {"name": "ws_runs", "arguments": {}}))
    raise AssertionError("dev ws_runs")
except agents.gateway.Denied:
    pass


def ws(tool, **args):
    r = asyncio.run(agents.gateway.call(boss["ctx"], "tools/call", {"name": tool, "arguments": args}))
    return r.get("isError", False), r["content"][0]["text"]


# ws_runs — только свой воркспейс.
schedules.runs = lambda name, n=20: asyncio.sleep(0, [{"name": name}])
assert set(json.loads(ws("ws_runs")[1])) == {"t", "dev"}
aud.clear()
err, text = ws("ws_runs", agent="a")
assert err and "CrossWorkspace" in text and any("отказ t" in m for m in aud), (text, aud)
# load: workspace — не через permissions, repos — rw или ro, main в workspace.yaml — имя.
bad_yaml("permissions: {workspace: {}}\n", "main в workspace.yaml", ws="t")
bad_yaml("repos: rwx\n", "repos", ws="t")
(tmp / "ws/t/workspace.yaml").write_text("access: other\nmain: [boss]\n")
try:
    agents.workspace("t"); raise AssertionError("main: [boss]")
except ValueError as e:
    assert "main — поля agent.yaml" in str(e), e
(tmp / "ws/t/workspace.yaml").write_text(MAIN)
shutil.rmtree(tmp / "ws/t/workspace/staff/agents/dev")
# Главный пишет в /workspace сам: ссылки наружу, кривое имя, огромный CLAUDE.md — отказ, а не чтение чужого.
t = tmp / "ws/t/workspace"
os.symlink(tmp / "ws/w/workspace/staff/agents/a", t / "staff/agents/evil")
os.symlink(tmp / "ws/w/workspace/staff/states/a", t / "staff/states/boss2")
agent("boss2", "", preflight=False, ws="t")
for n, what in (("evil", "за пределы"), ("boss2", "за пределы")):
    try:
        agents.load(n); raise AssertionError(n)
    except ValueError as e:
        assert what in str(e), e
os.unlink(t / "staff/agents/evil"), os.unlink(t / "staff/states/boss2"), shutil.rmtree(t / "staff/agents/boss2")
# staff/claude главного — тоже: ссылкой на чужое состояние его не подменить.
shutil.move(t / "staff/claude", t / "staff/claude.bak")
os.symlink(tmp / "ws/w/workspace/staff/states/a", t / "staff/claude")
for f in (lambda: agents.load("t"), lambda: agents.claude_dir("t")):
    try:
        f(); raise AssertionError("staff/claude")
    except ValueError as e:
        assert "за пределы" in str(e), e
os.unlink(t / "staff/claude"), shutil.move(t / "staff/claude.bak", t / "staff/claude")
# Расписания у главного нет: промпта нет, по cron ему нечего делать.
(tmp / "ws/t/workspace.yaml").write_text('access: other\nmain: {trigger: {cron: "0 9 * * *"}}\n')
try:
    agents.load("t"); raise AssertionError("trigger")
except ValueError as e:
    assert "trigger у главного нет" in str(e), e
(tmp / "ws/t/workspace.yaml").write_text(MAIN)
b = agents.load("t")
for f, body in ((".env", None),):  # CLAUDE.md главного читает сам claude в его контейнере, не коробка
    if body is None:
        os.symlink(tmp / "ws/w/workspace/CLAUDE.md", t / f)
    else:
        (t / f).write_text(body)
    try:
        agents.plan(b, ACC, "t"); raise AssertionError(f)
    except ValueError as e:
        assert ("за пределы" if body is None else "больше") in str(e), e
    (t / f).unlink()
agent("Bad_Name", "", ws="t")
assert "Bad_Name" not in agents.index()
shutil.rmtree(t / "staff/agents/Bad_Name")
# Дубль имени у двух не-admin воркспейсов — выключены оба: главный t не заберёт агента a из w.
agent("a", "", ws="t")
assert "a" not in agents.index()
shutil.rmtree(t / "staff/agents/a")
assert agents.index()["a"] == "w"

# Вызов в чужой воркспейс — отказ даже при can_ask: ["*"]; ассистенту — можно.
agent("x", 'permissions: {agents: {can_ask: ["*"]}}\n', ws="t")
try:
    asyncio.run(agents.dispatch_agent({"agent": "x", "perms": {"agents": {"can_ask": ["*"]}}},
                                      {"agent": "a", "task": "t"}))
    raise AssertionError("dispatch")
except agents.gateway.Denied as e:
    assert str(e).startswith("CrossWorkspace: x (t) → a (w)"), e
agents.load = (lambda real: lambda n: {**real(n), "resident": n == "x"})(agents.load)
agents.same_workspace({"agent": "x"}, "a")
try:
    asyncio.run(agents.run("x", "вопрос", None))  # ассистент — только живой процесс, в LXC ему нечего делать
    raise AssertionError("resident")
except ValueError as e:
    assert "только в разговоре" in str(e), e
# Подписки за ключом пула из /stats: только usable, current — где клиент сейчас; без /stats — пусто.
async def subs_check():
    import aiohttp
    from aiohttp import web as w
    from aiohttp.test_utils import TestServer
    async def stats(req):
        assert req.headers["x-api-key"] == "k"
        return w.json_response({"client": "me", "accounts": [{"name": "a", "usable": True, "clients": ["me"],
                                 "windows": {"7d": {"used": 0.8, "resets": "1970-01-01T00:01:00+00:00"}}},
                                {"name": "b", "usable": True, "clients": [], "blocked_until": "T"}, {"name": "c", "usable": False}]})
    app = w.Application(); app.router.add_get("/stats", stats)
    async with TestServer(app) as srv, aiohttp.ClientSession() as s:
        acc = {"kind": "key", "key": "k", "url": str(srv.make_url("")).rstrip("/"), "host": "x"}
        assert await agents._subs(s, acc) == [
            {"name": "a", "current": True, "until": None, "windows": [{"name": "7d", "used": 0.8, "reset": 60}]},
            {"name": "b", "current": False, "until": "T", "windows": []}]
        assert await agents._subs(s, {**acc, "url": acc["url"] + "/no"}) == []
asyncio.run(subs_check())

# Панель читает настройки каждую секунду: тот же текст второй раз не разбирается, правка видна сразу.
seen, safe_load = [], agents.yaml.safe_load
agents.yaml.safe_load = lambda s: seen.append(1) or safe_load(s)
y = agents.WS / "cached" / "workspace.yaml"
y.parent.mkdir(parents=True)
for t, n in ("title: один", 1), ("title: один", 1), ("title: два", 2):
    y.write_text(t)
    assert agents.workspace("cached")["title"] == t[7:] and len(seen) == n, (t, seen)
print("ok")
