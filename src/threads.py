"""Разговоры: сессия claude агента ↔ его сообщения в постоянной теме агента.

Тема у агента одна (`topics`). Разговор — строка `threads` на сессию: прогон по расписанию
начинает новый, ответ человека продолжает тот, на чьё сообщение он ответил реплаем; без
реплая — последний в теме. `msg_ids` — сообщения темы этого разговора, свои и человека.
`key` — ключ задачи разговора (номер тикета) у параллельного агента: один разговор на ключ.
"""

from actions import q

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS topics (agent text PRIMARY KEY, thread_id bigint NOT NULL)",
    """CREATE TABLE IF NOT EXISTS threads (
        id          bigserial PRIMARY KEY,
        agent       text NOT NULL,
        thread_id   bigint NOT NULL,
        session     text,
        status      text NOT NULL,                -- running или итог последнего прогона: ok|need_human|waiting|error
        msg_ids     bigint[] NOT NULL DEFAULT '{}',
        created_at  timestamptz NOT NULL DEFAULT now(),
        updated_at  timestamptz NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS threads_msgs ON threads USING gin (msg_ids)",
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS error text",  # текст ошибки последнего хода, для панели
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS title text",  # имя от человека, web.name_chats или task итога; пусто — web.title
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS key text",
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS note text",  # title последнего итога: что с задачей сейчас
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS due date",  # срок к note
    "ALTER TABLE threads ADD COLUMN IF NOT EXISTS archived boolean NOT NULL DEFAULT false",  # убран человеком из списка
    "CREATE UNIQUE INDEX IF NOT EXISTS threads_key ON threads (agent, key)",
]


async def init() -> None:
    for s in SCHEMA:
        await q(s)


async def topic(agent: str) -> int | None:
    rows = await q("SELECT thread_id FROM topics WHERE agent = %s", agent)
    return rows[0]["thread_id"] if rows else None


async def set_topic(agent: str, thread: int) -> None:
    await q("INSERT INTO topics VALUES (%s, %s) ON CONFLICT (agent) DO UPDATE SET thread_id = EXCLUDED.thread_id",
            agent, thread)


async def save(tid: int | None, agent: str, thread: int, session: str | None, status: str,
               error: str | None = None, key: str | None = None,
               note: str | None = None, title: str | None = None, due: str | None = None) -> int:
    """error — текст ошибки хода; любой следующий save его стирает. key переходит к этому разговору; title — только в пустое;
    due — срок ГГГГ-ММ-ДД, меняется вместе с note: нет в новом итоге — срока больше нет. Новый ход возвращает разговор из архива."""
    if key:  # прежний разговор задачи больше никого не ждёт
        await q("UPDATE threads SET key = NULL, status = CASE WHEN status = 'running' THEN status ELSE 'ok' END "
                "WHERE agent = %s AND key = %s AND id <> %s", agent, key, tid or 0)
    if tid:
        await q("UPDATE threads SET session = coalesce(%s, session), status = %s, error = %s, updated_at = now(), archived = false, "
                "thread_id = CASE WHEN thread_id = 0 THEN %s ELSE thread_id END, key = coalesce(%s, key), "
                "due = CASE WHEN %s::text IS NULL THEN due ELSE %s::date END, note = coalesce(%s, note), title = coalesce(title, %s) WHERE id = %s",
                session, status, error, thread, key, note, due, note, title, tid)
        return tid
    return (await q("INSERT INTO threads (agent, thread_id, session, status, error, key, note, title, due) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING id", agent, thread, session, status, error, key, note, title, due))[0]["id"]


async def by_key(agent: str, key: str) -> int | None:
    rows = await q("SELECT id FROM threads WHERE agent = %s AND key = %s", agent, key)
    return rows[0]["id"] if rows else None


async def delete(where: str, *args) -> list[dict]:
    """Удалить разговоры и решённые карточки их сессий; где есть нерешённое действие — не трогать:
    карточка в Telegram жива, одобрение выполнило бы действие разговора, которого нет."""
    return await q(f"""WITH d AS (DELETE FROM threads t WHERE {where} AND NOT EXISTS (
        SELECT 1 FROM pending_actions p WHERE p.session = t.session AND p.status IN ('pending', 'editing'))
        RETURNING agent, session),
      p AS (DELETE FROM pending_actions WHERE session IN (SELECT session FROM d))
    SELECT * FROM d""", *args)


async def add_msgs(tid: int, ids: list[int]) -> None:
    await q("UPDATE threads SET msg_ids = msg_ids || %s::bigint[] WHERE id = %s", ids, tid)


async def get(tid: int) -> dict | None:
    rows = await q("SELECT * FROM threads WHERE id = %s", tid)
    return rows[0] if rows else None


async def find(thread: int, msg_id: int | None, agents: list[str]) -> dict | None:
    """Разговор по сообщению, на которое ответили; нет такого — последний в теме. agents — агенты
    группы: номера тем и сообщений в группах разных воркспейсов совпадают. Последний — чьё
    сообщение ниже всех: прогон без сообщения человек не видел."""
    rows = await q("SELECT * FROM threads WHERE thread_id = %s AND agent = ANY(%s) "
                   "ORDER BY coalesce(%s = ANY(msg_ids), false) DESC, "
                   "(SELECT max(x) FROM unnest(msg_ids) x) DESC NULLS LAST, updated_at DESC LIMIT 1",
                   thread, agents, msg_id)
    return rows[0] if rows else None


async def latest(owner: int, msg_id: int | None, agent: str) -> dict | None:
    """В личке: разговор сообщения, на которое ответили, чей бы он ни был; иначе — куда переключили ассистента."""
    rows = await q("SELECT * FROM threads WHERE thread_id = %s AND (agent = %s OR %s = ANY(msg_ids)) "
                   "ORDER BY coalesce(%s = ANY(msg_ids), false) DESC, updated_at DESC LIMIT 1",
                   owner, agent, msg_id, msg_id)
    return rows[0] if rows else None
