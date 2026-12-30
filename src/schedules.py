"""Экран «Расписание» панели: расписания DBOS и журнал их запусков `runs`.

Пауза хранится в самой DBOS (`workflow_schedules.status`): переживает рестарт и apply_schedules,
своя таблица не нужна. Журнал пишет add() из flows: итог purge и прогонов агентов по триггеру —
по расписанию и mail по письму. Чистит его purge по сроку хранения.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter
from dbos import DBOS

import actions
import agents

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS runs (
        id        bigserial PRIMARY KEY,
        name      text NOT NULL,                  -- расписание: purge, agent-<имя>
        started   timestamptz NOT NULL,
        finished  timestamptz NOT NULL DEFAULT now(),
        status    text NOT NULL,                  -- ok|need_human|error|skipped
        text      text NOT NULL DEFAULT '',
        thread    bigint)""",
    "CREATE INDEX IF NOT EXISTS runs_name ON runs (name, started DESC)",
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS tags text[] NOT NULL DEFAULT '{}'",  # метки итога из JSON агента
    "CREATE TABLE IF NOT EXISTS paused (agent text PRIMARY KEY)",  # пауза trigger.mail: расписания DBOS у него нет
]



def scripts() -> dict[str, tuple]:
    """Скрипты в панели: расписание → имя, что делает, в каком воркспейсе показан. Сама очистка — на всю коробку."""
    return {"purge": ("Очистка", "Удаляет старые разговоры и историю запусков.", "assistant")} | {
        f"agent-{n}": ("Разбор дня", "Главный агент перечитывает ваши разговоры с ним с прошлого разбора, записывает важное "
                       "в память и заметки и чинит битые ссылки. Разговоров не было — модель не запускается.", n)
        for n, c in agents.configs().items() if c["main"]}


async def init() -> None:
    for s in SCHEMA:
        await actions.q(s)


async def listing() -> list[dict]:
    out, known = [], scripts()
    for s in sorted(await DBOS.list_schedules_async(), key=lambda s: s["schedule_name"]):
        now = datetime.now(ZoneInfo(s["cron_timezone"] or "UTC"))
        title, about, ws = known.get(s["schedule_name"], (s["schedule_name"], "", None))
        log = await runs(s["schedule_name"], 60 if ws else 1)  # у скрипта журнал — его список в панели
        out.append({"name": s["schedule_name"], "title": title, "about": about, "workspace": ws, "cron": s["schedule"], "status": s["status"],
                    "next": croniter(s["schedule"], now).get_next(datetime) if s["status"] == "ACTIVE" else None,
                    "last": next(iter(log), None), "runs": log if ws else []})
    for n, c in agents.configs().items():  # только trigger.mail: расписания DBOS нет, пауза — своя таблица
        if c["mail"] and not c["cron"]:
            out.append({"name": f"agent-{n}", "workspace": None, "status": "PAUSED" if await paused(n) else "ACTIVE", "next": None, "runs": []})
    return out


async def runs(name: str, n: int = 20, work: bool = False) -> list[dict]:
    """Журнал запусков; у агента без cron (mail) — тоже есть, пишет turn. work — без пустых (skipped)."""
    return await actions.q("SELECT started, finished, status, text, thread, tags FROM runs WHERE name = %s "
                           + ("AND status <> 'skipped' " if work else "") + "ORDER BY started DESC LIMIT %s", name, n)


async def today() -> dict[str, int]:
    """Сколько прогонов с работой сегодня, по расписаниям, — для карточки воркспейса."""
    return {r["name"]: r["n"] for r in await actions.q(
        "SELECT name, count(*) AS n FROM runs WHERE status <> 'skipped' "
        "AND started >= date_trunc('day', now(), %s) GROUP BY name", agents.TZ)}


async def failing() -> dict[str, str]:
    """Расписания, у которых последний запуск упал до разговора, — preflight: в списке разговоров его нет."""
    rows = await actions.q("SELECT name, text FROM (SELECT DISTINCT ON (name) * FROM runs ORDER BY name, started DESC) r "
                           "WHERE status = 'error' AND thread IS NULL")
    return {r["name"]: r["text"] for r in rows}


async def paused(agent: str) -> bool:
    """Есть cron — пауза его расписания DBOS действует и на письма; только почта — своя таблица."""
    if s := await DBOS.get_schedule_async(f"agent-{agent}"):
        return s["status"] == "PAUSED"
    return bool(await actions.q("SELECT 1 FROM paused WHERE agent = %s", agent))


async def pause(agent: str, on: bool) -> None:
    await actions.q("INSERT INTO paused VALUES (%s) ON CONFLICT DO NOTHING" if on else
                    "DELETE FROM paused WHERE agent = %s", agent)


async def add(name: str, started: datetime | None, status: str, text: str, thread: int | None = None,
              tags: list[str] | None = None) -> None:
    await actions.q("INSERT INTO runs (name, started, status, text, thread, tags) "
                    "VALUES (%s, coalesce(%s, now()), %s, %s, %s, %s)",
                    name, started, status, text[:500], thread, tags or [])


PERIODS = (f"(VALUES (1, 'сегодня', date_trunc('day', now(), '{agents.TZ}')), "
           f"(2, 'эта неделя', date_trunc('week', now(), '{agents.TZ}')), "
           "(3, '7 дней', now() - interval '7 days')) p(n, period, since)")


async def stats(name: str) -> list[dict]:
    """Сводка журнала с начала дня, с понедельника и за 7 суток: прогоны с работой по статусам, пустые
    (preflight без работы) отдельно, время работы и счёт меток итога."""
    rows = await actions.q(
        "SELECT period, count(r.status) FILTER (WHERE r.status <> 'skipped') AS runs, "
        "count(*) FILTER (WHERE r.status = 'ok') AS ok, count(*) FILTER (WHERE r.status = 'need_human') AS need_human, "
        "count(*) FILTER (WHERE r.status = 'error') AS error, count(*) FILTER (WHERE r.status = 'skipped') AS skipped, "
        "round(avg(extract(epoch FROM r.finished - r.started)) FILTER (WHERE r.status <> 'skipped'))::int AS avg_sec, "
        "round(max(extract(epoch FROM r.finished - r.started)) FILTER (WHERE r.status <> 'skipped'))::int AS max_sec "
        f"FROM {PERIODS} LEFT JOIN runs r ON r.name = %s AND r.started >= p.since "
        "GROUP BY p.n, period ORDER BY p.n", name)
    tags = await actions.q(f"SELECT period, t AS tag, count(*) AS n FROM {PERIODS} "
                           "JOIN runs r ON r.name = %s AND r.started >= p.since, unnest(r.tags) t "
                           "GROUP BY period, t ORDER BY n DESC", name)
    for r in rows:
        r["tags"] = {t["tag"]: t["n"] for t in tags if t["period"] == r["period"]}
    return rows
