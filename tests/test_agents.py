"""Настройки агентов с диска: workspace.yaml, agent.yaml, границы воркспейса, доступ к модели, лимиты и каталог моделей.

Здесь claude есть в образе коробки, поэтому главный admin-воркспейса — resident. Прогоны — в test_flows.py.
"""

import os
import shutil
import time

import box
from box import WS, agent, write

os.environ["PATH"] = f"{box.BIN}:{os.environ['PATH']}"
os.environ |= {"POOL_RELAY": "https://pool.example:8445", "ACCESS_OTHER_URL": "https://pool.example:8443", "ACCESS_OTHER_KEY": "ko",
               "ACCESS_SUB_TOKEN": "tok", "ACCESS_DIRECT_KEY": "kd", "ACCESS_BAD_KEY": "x", "ACCESS_BAD_TOKEN": "y"}
import agents  # noqa: E402

W, T = WS / "w/workspace", WS / "t/workspace"
write("w/workspace.yaml", "title: W\n")
write("w/keys.env", "MAIL_GMAIL_USER=me@gmail.com\nMAIL_GMAIL_PASS=x\nMAIL_MAILRU_USER=\n")
write("t/workspace.yaml", "main: {}\n")
agent("w", "a")


def fails(what, fn, *args):
    try:
        fn(*args)
    except ValueError as e:
        assert what in str(e), (what, e)
        return
    raise AssertionError(f"прошло, а ждали отказ: {what}")


def bad(yaml, what, ws="w"):
    d = agent(ws, "q", yaml)
    fails(what, agents.load, "q")
    shutil.rmtree(d)


def config():
    (box.NOTES / "purchases").mkdir()
    for y, t in ("title: Мой агент", "Мой агент"), ('title: ""', "named"), ("model: haiku", "named"):  # имя в панели
        d = agent("w", "named", y)
        assert agents.load("named")["title"] == t, y
    shutil.rmtree(d)
    bad("limits: {max_turns: 0}", "limits.max_turns")
    for days in ("0", "60", "x"):
        bad(f"retention_days: {days}", "retention_days")
    bad("repos: rwx", "repos")
    bad("permissions: {workspace: {}}", "main в workspace.yaml")
    for k in ("access: x", "main: true", "admin: true", "resident: true", "network: x"):
        bad(k, "workspace.yaml")
    # Агент не шире воркспейса: ящики, триггер, заметки.
    bad("trigger: {mail: [gmail]}", "trigger.mail", ws="t")
    bad("permissions: {mail: {accounts: [mailru]}}", "permissions.mail.accounts")
    bad("permissions: {notes: {read: [purchases/*]}}", "permissions.notes.read")
    write("w/workspace.yaml", "notes: {read: [purchases/*]}\ndefaults: {model: sonnet}\nicon: 7\n")
    bad('permissions: {notes: {read: ["*"]}}', "permissions.notes.read")
    bad('permissions: {notes: {read: ["purchases/../*"]}}', "notes.read")
    d = agent("w", "q", "trigger: {mail: [gmail]}\npermissions: {notes: {read: [purchases/*]}}")
    q = agents.load("q")
    assert q["mail"] == ["gmail"] and q["notes"] == ["purchases"] and q["model"] == "sonnet" and q["access"] is None
    assert agents.workspace("w")["icon"] == "7"
    shutil.rmtree(d)
    # Репозитории — только по полю repos.
    (W / "repos").mkdir()
    for y, want in ("", None), ("repos: ro", True), ("repos: rw", False):
        d = agent("w", "q", y)
        disks = agents.plan(agents.load("q"), agents.access(None), "t")["disks"]
        assert disks.get("/workspace/repos", (0, None))[1] is want, (y, disks)
    shutil.rmtree(d)
    # Мост — один на воркспейс.
    write("w/workspace.yaml", "network: [a]")
    fails("network — имя моста", agents.load, "a")
    write("w/workspace.yaml", "network: incusbr-p9")
    write("x/workspace.yaml", "network: incusbr-p9")
    fails("мост incusbr-p9 уже у x", agents.load, "a")
    shutil.rmtree(WS / "x")
    # Правка файла видна сразу, кривой воркспейс и агент не мешают остальным.
    write("w/workspace.yaml", "title: два")
    assert agents.workspace("w")["title"] == "два"
    agent("w", "broken", "limits: 1")
    write("half/workspace.yaml", "main: {")
    agent("half", "h")
    assert set(agents.configs()) == {"a", "t"}
    shutil.rmtree(W / "staff/agents/broken"), shutil.rmtree(WS / "half")


def main_agent():
    write("t/workspace.yaml", "main: [boss]")
    fails("main — поля agent.yaml", agents.workspace, "t")
    write("t/workspace.yaml", 'main: {trigger: {mail: [gmail]}}')
    fails("trigger.mail у главного нет", agents.load, "t")
    # Главный — сам воркспейс: имя = id, настройки — main:, история — staff/claude.
    write("adm/workspace.yaml", "access: other\nadmin: true\nmain: {permissions: {mail: {accounts: [mailru]}}}")
    q = agents.load("adm")
    assert q["resident"] and q["dm"] and q["main"] and q["access"] == "other" and q["prompt"] == "", q
    assert q["state"] == WS / "adm/workspace/staff/claude" == agents.claude_dir("adm")
    p = agents.plan(q, agents.access("other"), "t")  # рядом с оркестратором: без дисков, к пулу напрямую
    assert p["cwd"] == "/workspace" and not p["disks"] and p["env"]["ANTHROPIC_BASE_URL"] == "https://pool.example:8443", p
    assert agents.workspace("adm")["icon"] == "A"
    write("t/workspace.yaml", "main: {permissions: {mail: {accounts: [mailru]}}}")
    fails("permissions.mail.accounts", agents.load, "t")  # не ассистент: не шире воркспейса
    write("t/workspace.yaml", "main: {}")
    q = agents.load("t")
    assert not q["resident"] and not q["dm"] and list(agents.plan(q, agents.access(None), "t")["disks"]) == ["/workspace"]
    assert q["cron"] == agents.DAILY  # разбор дня у главного по умолчанию
    write("t/workspace.yaml", 'main: {trigger: {cron: ""}}')
    assert agents.load("t")["cron"] is None
    write("t/workspace.yaml", "main: {}")
    # Имя одно на коробку: главного фоновому не взять, у двух воркспейсов — выключены оба, у admin — его.
    d = agent("w", "adm")
    assert agents.index()["adm"] == "adm" and agents.load("adm")["main"]
    shutil.rmtree(d)
    dup, name = agent("t", "a"), agent("t", "Bad_Name")
    assert "a" not in agents.index() and "Bad_Name" not in agents.index()
    shutil.rmtree(dup), shutil.rmtree(name)
    assert agents.index()["a"] == "w"
    d = agent("adm", "a")
    assert agents.index()["a"] == "adm"
    shutil.rmtree(d)


def links():
    """Главный пишет в /workspace сам: ссылка наружу и огромный файл — отказ, а не чтение чужого."""
    agent("t", "own")
    (W / "staff/states/a").mkdir(parents=True)
    for link, to, name in (("staff/agents/evil", "staff/agents/a", "evil"), ("staff/states/own", "staff/states/a", "own"),
                           ("staff/claude", "staff/states/a", "t"), ("staff/agents/own/PROMPT.md", "staff/agents/a/PROMPT.md", "own")):
        f = T / link
        shutil.rmtree(f) if f.is_dir() else f.unlink(missing_ok=True)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.symlink_to(W / to)
        fails("за пределы", agents.load, name)
        f.unlink()
        if f.name == "PROMPT.md":
            f.write_text("p")
    (T / ".env").symlink_to(W / "../workspace.yaml")
    fails("за пределы", lambda: agents.plan(agents.load("t"), agents.access(None), "t"))
    (T / ".env").unlink()
    (T / "CLAUDE.md").write_text("x" * (agents.MAX_TEXT + 1))  # фоновому — в argv, длиннее ядро не примет
    fails("больше", lambda: agents.plan(agents.load("own"), agents.access(None), "t"))
    (T / "CLAUDE.md").unlink()


def access():
    assert agents.access("other") == {"kind": "key", "key": "ko", "url": "https://pool.example:8443", "host": "pool.example"}
    assert agents.access("sub") == {"kind": "subscription", "token": "tok", "url": agents.API}
    assert agents.access("direct") == {"kind": "key", "key": "kd", "url": agents.API, "host": None}
    for name in ("bad", "none"):
        fails("ровно один", agents.access, name)
    # Ключи модели в env агента — только из доступа, а не из .env, который пишет человек.
    (T / ".env").write_text("ANTHROPIC_API_KEY=human\nCLAUDE_CODE_OAUTH_TOKEN=human\nMY=1\n")
    env = lambda acc: {k: v for k, v in agents.plan(agents.load("t"), agents.access(acc), "t")["env"].items()
                       if k in (*agents.MODEL_VARS, "MY")}
    assert env("sub") == {"MY": "1", "CLAUDE_CODE_OAUTH_TOKEN": "tok"}, env("sub")
    assert env("other") == {"MY": "1", "ANTHROPIC_API_KEY": "ko", "ANTHROPIC_BASE_URL": "https://pool.example:8445"}, env("other")
    assert env("direct") == {"MY": "1", "ANTHROPIC_API_KEY": "kd"}, env("direct")


def sessions():
    """Очистка: журнал, каталог сессии и session-env; соседняя сессия и memory/ целы. Агента z в индексе нет — папку удалили."""
    c = W / "staff/states/z/.claude"
    for f in ("projects/-agent/s9.jsonl", "projects/-agent/s9/sub.jsonl", "session-env/s9/x",
              "projects/-agent/s8.jsonl", "projects/-agent/memory/m.md"):
        (c / f).parent.mkdir(parents=True, exist_ok=True)
        (c / f).write_text("")
    os.utime(c / "projects/-agent/s8.jsonl", (time.time() - 2 * 86400,) * 2)
    assert agents.stale("z", 1) == {"s8"} and agents.stale("z", 3) == set()
    agents.forget("z", "s9"), agents.forget("z", None)
    left = sorted(str(f.relative_to(c)) for f in c.rglob("*") if f.is_file())
    assert left == ["projects/-agent/memory/m.md", "projects/-agent/s8.jsonl"] and not (c / "session-env/s9").exists(), left


async def pool():
    """Каталог моделей и лимиты по сети: имя семейства — новейшая модель, полное имя закрепляет версию, пул лежит — прежнее."""
    acc = agents.access(None)
    assert [await agents.latest(m) for m in ("opus", "claude-opus-9", "sonnet")] == ["claude-opus-9-1", "claude-opus-9", "sonnet"]
    agents.REREAD = 0  # сутки прошли
    box.MODELS[:] = []
    assert await agents.latest("opus") == "claude-opus-9-1"

    box.LIMITS.update({"status": "allowed", "5h-utilization": 0.4, "5h-reset": 60, "7d-utilization": 0.8, "7d-reset": 70})
    box.STATS.update({"client": "me", "accounts": [
        {"name": "a", "usable": True, "clients": ["me"], "windows": {"7d": {"used": 0.8, "resets": "1970-01-01T00:01:00+00:00"}}},
        {"name": "b", "usable": True, "clients": [], "blocked_until": "T"}, {"name": "c", "usable": False}]})
    got = await agents.limits(acc)
    assert got["status"] == "allowed" and [(w["name"], w["used"], w["reset"]) for w in got["windows"]] == [("5h", 0.4, 60), ("7d", 0.8, 70)], got
    assert got["subs"] == [{"name": "a", "current": True, "until": None, "windows": [{"name": "7d", "used": 0.8, "reset": 60}]},
                           {"name": "b", "current": False, "until": "T", "windows": []}], got
    assert await agents.limits(agents.access("direct")) is None  # у прямого ключа лимитов нет
    assert "error" in await agents.limits({**acc, "url": "http://127.0.0.1:1"})


async def test():
    await box.network()
    config()
    main_agent()
    links()
    access()
    sessions()
    await pool()

box.run(test)
