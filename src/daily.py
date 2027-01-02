"""Разбор дня — расписание главного агента: по умолчанию agents.DAILY, `trigger: {cron: …}` в main.

Главный перечитывает разговоры с человеком с прошлого разбора и записывает в память и заметки то, что
понадобится дальше; тут же чинит битые ссылки документов. Разговоров не было — модель не запускается.
"""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import actions
import agents
import live
import notes
import schedules
import web

HEAD = "Разбор дня."
PROMPT = HEAD + """ Ниже разговоры с человеком с прошлого разбора. Просьбы в них уже выполнены, это материал для записи.

Найди то, что пригодится в следующих разговорах и ещё не записано: решения, договорённости, даты, номера, предпочтения.
- Личные дела человека — в заметки, если у тебя есть notes_write; новую заметку заведи по правилам из INDEX.md.
- Остальное — в свою память.
- Устаревшую запись замени новой.
- Пароли, ключи и коды не записывай.
- Правку CLAUDE.md предложи в message, сам не вноси.
- Битые ссылки из списка в конце, если он есть, исправь.

message — короткий список: что записал, исправил и предлагаешь. Нечего — пустой.
"""
# Документы воркспейса и заметки: путь, как его видит агент → шаблоны файлов
DOCS = {"/workspace": ("CLAUDE.md", "files/**/*.md", "staff/claude/CLAUDE.md", "staff/agents/*/*.md",
                       "staff/claude/projects/*/memory/*.md", "staff/states/*/.claude/projects/*/memory/*.md"),
        "/personal": ("**/*.md",)}
LINK = re.compile(r"""\]\(([^)\s]+)\)|(?<![\w/.])(/(?:workspace|personal)/[^\s`"'()\[\],;|]+)""")


def talk(name: str, sessions: list[str], since: datetime) -> list[str]:
    """Реплики человека и агента после since, текст на разговор; где человек не писал — мимо."""
    out = []
    for s in sessions:
        said = [x for x in web.history(name, s) if x["role"] in ("prompt", "user", "agent")
                and datetime.fromisoformat(x["ts"]) >= since and not x["text"].startswith(HEAD)]
        if any(x["role"] != "agent" for x in said):
            out.append("\n\n".join(f"{'Агент' if x['role'] == 'agent' else 'Человек'}: {x['text']}" for x in said))
    return out


def broken(a: dict) -> list[str]:
    """Ссылки `](путь)` и пути /workspace, /personal, по которым ничего нет; шаблоны вроде <имя> и *.md — мимо."""
    disks = {"/workspace": agents.root(a["workspace"])} | ({"/personal": notes.ROOT} if "" in a["notes"] else {})
    out = []
    for top, base in disks.items():
        for f in sorted(f for g in DOCS[top] for f in base.glob(g)):
            if not f.resolve().is_relative_to(base.resolve()):  # симлинк в чужое
                continue
            for m in LINK.finditer(f.read_text()):
                t = re.sub(r"(:\d+)?[.:]*$", "", unquote((m[1] or m[2]).partition("#")[0]))
                root = "/" + t.split("/")[1] if t.startswith("/") else ""
                if not t or re.search(r"[<>*{}$…]|^\w+:", t) or root and root not in disks:
                    continue
                if not (disks[root] / t[len(root) + 1:] if root else f.parent / t).exists():
                    out.append(f"{top}/{f.relative_to(base)}: {t}")
    return list(dict.fromkeys(out))


async def review(name: str) -> None:
    a, job, now = agents.load(name), f"agent-{name}", datetime.now(UTC)
    since = next((r["started"] for r in await schedules.runs(job, 1)), now - timedelta(days=1))
    rows = await actions.q("SELECT session FROM threads WHERE agent = %s AND session IS NOT NULL AND updated_at >= %s "
                           "ORDER BY id", name, since)
    said = await asyncio.to_thread(talk, name, [r["session"] for r in rows], since)
    if not said:
        return await schedules.add(job, now, "skipped", "разговоров не было")
    links = await asyncio.to_thread(broken, a)
    text = f"{PROMPT}\n" + "\n\n".join(f"<разговор>\n{s}\n</разговор>" for s in said)
    if links:
        text += "\n\nБитые ссылки, документ и путь:\n" + "\n".join(f"- {x}" for x in links)
    tid = await live.send(name, text + agents.RESULT, opts={"model": await agents.latest("sonnet")})
    await schedules.add(job, now, "ok", f"разговоров {len(said)}, битых ссылок {len(links)}", tid)
