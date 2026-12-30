"""Разбор дня: разговоры и битые ссылки уходят главному, без разговоров модель молчит; новая сессия знает свежие записи."""

import asyncio

import box
from box import NOTES, WS, api, until, write

import actions
import daily
import live
import threads

write("w/workspace.yaml", 'notes: {read: ["*"]}\nmain: {trigger: {cron: "0 8 1 1 *"}, permissions: {notes: {read: ["*"]}}}\n')
write("w/workspace/CLAUDE.md", "Стенды — /workspace/files/stands.md, агент — /workspace/staff/agents/<имя>/, всё — `/workspace/files/*.md`.\n")
write("w/workspace/files/stands.md", "[назад](../CLAUDE.md#top) [сайт](https://acme.dev/x) [план](plan.md) /workspace/files/old.md:12.\n")
(WS / "w/workspace/files/link.md").symlink_to(write("other/secret.md", "[x](leak.md)"))
(NOTES / "INDEX.md").write_text("[кот](cat%20a.md) [пёс](dog.md)\n")
(NOTES / "cat a.md").write_text("см. /personal/INDEX.md\n")

ASKED: list[dict] = []


def model(req):
    ASKED.append(req)
    return '{"status": "ok", "message": "", "summary": ""}' if req["text"].startswith(daily.HEAD) else f"ответ: {req['text']}"


async def talk(text, tid=None):
    tid = (await api("POST", "/api/send", json={"text": text, "agent": "w", **({"thread": tid} if tid else {})}))["thread"]
    await until(lambda: any(r["text"] == text for r in ASKED))
    await over(tid)
    return tid


async def over(tid):
    async def idle():
        return (await threads.get(tid))["status"] == "ok"
    await until(idle)


async def review(n):
    """«Запустить» в карточке главного; n-я запись журнала."""
    await api("POST", "/api/schedules/agent-w", json={"action": "run"})

    async def rows():
        r = await actions.q("SELECT * FROM runs WHERE name = 'agent-w' ORDER BY id")
        return len(r) == n and r
    return (await until(rows))[-1]


async def test():
    box.model = model
    await box.start()
    assert (await review(1))["status"] == "skipped" and not ASKED

    tid = await talk("кота зовут Барсик")
    r = await review(2)
    await over(r["thread"])
    asked, = [x["text"] for x in ASKED if x["text"].startswith(daily.HEAD)]
    assert r["status"] == "ok" and "Человек: кота зовут Барсик\n\nАгент: ответ: кота зовут Барсик" in asked, (r, asked)
    links = [s for s in asked.splitlines() if s.startswith("- /")]
    assert links == ["- /workspace/files/stands.md: plan.md", "- /workspace/files/stands.md: /workspace/files/old.md",
                     "- /personal/INDEX.md: dog.md"], links
    assert not [c for c in box.said() if "Разбор" in str(c)]  # записывать нечего — человеку ничего
    # В панели разбор — скрипт воркспейса со своим журналом, а не расписание в карточке главного.
    s, = [x for x in await api("GET", "/api/schedules") if x["name"] == "agent-w"]
    assert (s["title"], s["workspace"]) == ("Разбор дня", "w") and [(x["status"], x["thread"]) for x in s["runs"]] == [
        ("ok", r["thread"]), ("skipped", None)], s
    card = await api("GET", "/api/agents/w")
    assert not card["cron"] and not card["schedule"] and not card["last"], card
    # Сам разбор — не разговор; уже разобранное второй раз не идёт.
    n = len(ASKED)
    assert (await review(3))["status"] == "skipped" and len(ASKED) == n

    await talk("дальше")  # в запасном процессе, поднятом во время разбора

    # Запасной процесс прочёл оглавления при старте: они поменялись — новому разговору нужен новый, начатому прежний.
    pid = {x["text"]: x["pid"] for x in ASKED}["кота зовут Барсик"]
    for f in (WS / "w/workspace/staff/claude/projects/-workspace/memory/MEMORY.md", NOTES / "INDEX.md"):
        await until(lambda: any(c.tid is None and c.proc for c in live.POOL["w"]))
        spare = next(c for c in live.POOL["w"] if c.tid is None)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"новое {f.name}")
        new = await talk(f"что нового в {f.name}?")
        assert live.chat_of(new) is not spare, f
    await talk("а кота?", tid)
    assert ASKED[-1]["pid"] == pid


box.run(test)
