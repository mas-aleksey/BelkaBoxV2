"""Внешние действия агентов: предложение → карточка в теме → «Одобрить» → исполнитель.

Агент только предлагает (инструмент Gateway пишет строку `pending`). Исполняет оркестратор
после кнопки и не больше одного раза: `pending → executing` одним UPDATE, второй клик строку
уже не найдёт. Упал посреди исполнения — после рестарта `failed_unknown` и вопрос в тему,
повтора нет. «Поправить» — `editing`, следующий ответ в теме делает его `superseded` и
уходит агенту через --resume; новое предложение — новая строка. Человек ответил в чате сам —
карточка не создаётся, а ждущая закрывается как `answered`.
"""

import asyncio
import json
import logging
import os
from contextlib import suppress

import psycopg
from psycopg.rows import dict_row

import gateway

log = logging.getLogger("actions")
DB = os.environ.get("DATABASE_URL", "")
CONN: psycopg.AsyncConnection | None = None
LOCK = asyncio.Lock()
SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_actions (
    id          bigserial PRIMARY KEY,
    agent       text NOT NULL,
    tool        text NOT NULL,
    payload     jsonb NOT NULL,
    summary     text NOT NULL,
    status      text NOT NULL DEFAULT 'pending',  -- ключи STATUS
    thread_id   bigint,
    session     text,
    message_id  bigint,                           -- карточка в Telegram: панель правит её текст
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
)"""
EXECUTORS: dict = {}  # tool → async fn(row); регистрирует модуль инструмента
REPLIES: dict = {}  # tool → fn(agent, payload): тексты, которые человек написал после вопроса; для чатов
STATUS = {"pending": "ждёт решения", "editing": "ждёт правку", "executing": "выполняется", "executed": "выполнено",
          "rejected": "отклонено", "answered": "уже ответил сам", "superseded": "заменено правкой", "failed": "ошибка",
          "failed_unknown": "прервано рестартом, проверь"}
CARD = 3500  # знаков в карточке: у Telegram предел 4096, остальное — под итог
TOLD = "\n\nРешения человека по действиям: "  # хвост сообщения агенту, панель его не показывает


async def q(sql: str, *args) -> list[dict]:
    """Одно соединение на всех. Пустой запрос вперёд ловит обрыв: сам sql повторять нельзя, он мог выполниться.
    ponytail: запросы идут по очереди; станут долгими — psycopg_pool."""
    global CONN
    async with LOCK:
        if CONN:
            with suppress(psycopg.OperationalError):
                await CONN.execute("")
        if not CONN or CONN.closed:
            CONN = await psycopg.AsyncConnection.connect(DB, autocommit=True, row_factory=dict_row)
        cur = await CONN.execute(sql, args)
        return await cur.fetchall() if cur.description else []


async def init() -> list[dict]:
    """Схема и зависшие исполнения прошлого процесса: их не повторяем, а спрашиваем."""
    await q(SCHEMA)
    await q("ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS message_id bigint")
    return await q("UPDATE pending_actions SET status = 'failed_unknown', updated_at = now() "
                   "WHERE status = 'executing' RETURNING *")


async def propose(ctx: dict, tool: str, payload: dict, summary: str) -> dict:
    """Из инструмента Gateway: строка pending, id — в итог прогона, карточку постит flow."""
    if (n := len(full({"id": 10**9, "agent": ctx["agent"], "payload": payload, "summary": summary}))) > CARD:
        raise ValueError(f"не помещается в карточку, а человек одобряет то, что видит: {n} знаков из {CARD}, сократи")
    if await answered({"agent": ctx["agent"], "tool": tool, "payload": payload}):
        return {"status": "answered", "note": "Человек уже ответил на это сам, карточки не будет. Не повторяй."}
    row = (await q("INSERT INTO pending_actions (agent, tool, payload, summary) VALUES (%s, %s, %s, %s) "
                   "RETURNING id", ctx["agent"], tool, json.dumps(payload), summary))[0]
    ctx.setdefault("actions", []).append(row["id"])
    return {"action_id": row["id"], "status": "pending",
            "note": "Действие ждёт одобрения человека в теме. Не повторяй его, заверши ответ."}


async def answered(row: dict) -> bool:
    """Человек сам написал в чат после вопроса. Отправленное коробкой не считается: иначе одобренный ответ
    закрыл бы соседнюю карточку. ponytail: своё узнаётся по тексту — разметку Telegram может вернуть иначе.
    Чат не прочитался — считаем, что не ответил: решит человек."""
    if row["tool"] not in REPLIES:
        return False
    try:
        texts = await asyncio.to_thread(REPLIES[row["tool"]], row["agent"], row["payload"])
    except Exception as e:
        log.warning("ответ человека не проверен, %s: %s", row["tool"], e)
        return False
    sent = await q("SELECT payload->>'text' AS text FROM pending_actions WHERE agent = %s AND status IN ('executing', 'executed')",
                   row["agent"]) if texts else []
    return bool({t.strip() for t in texts} - {r["text"] for r in sent})


async def sweep() -> None:
    """Закрыть ждущие карточки, на которые человек ответил в чате сам."""
    import tg

    for row in await q("SELECT * FROM pending_actions WHERE status = 'pending' AND thread_id IS NOT NULL AND tool = ANY(%s)", list(REPLIES)):
        if await answered(row) and (row := await decide(row["id"], "answered")):
            await tg.sync_card(row, STATUS["answered"])


async def sweeper() -> None:
    while True:
        await asyncio.sleep(180)
        try:
            await sweep()
        except Exception:
            log.exception("проверка ждущих карточек")


async def attach(ids: list[int], thread: int, session: str | None) -> list[dict]:
    return await q("UPDATE pending_actions SET thread_id = %s, session = %s, updated_at = now() "
                   "WHERE id = ANY(%s) RETURNING *", thread, session, ids)


async def decide(aid: int, verdict: str) -> dict | None:
    """Кнопка. Строка меняется, только если ещё pending; иначе None — клик игнорируется."""
    status = {"approve": "executing", "reject": "rejected", "edit": "editing", "answered": "answered"}[verdict]
    rows = await q("UPDATE pending_actions SET status = %s, updated_at = now() "
                   "WHERE id = %s AND status = 'pending' RETURNING *", status, aid)
    return rows[0] if rows else None


async def execute(row: dict) -> str:
    """Только для строки, которую decide() перевёл в executing."""
    if await answered(row):
        await q("UPDATE pending_actions SET status = 'answered', updated_at = now() WHERE id = %s", row["id"])
        return f"не отправлено: {STATUS['answered']}"
    try:
        await EXECUTORS[row["tool"]](row)
    except Exception as e:
        log.exception("действие #%s", row["id"])
        await q("UPDATE pending_actions SET status = 'failed', updated_at = now() WHERE id = %s", row["id"])
        return f"ошибка: {e}"
    await q("UPDATE pending_actions SET status = 'executed', updated_at = now() WHERE id = %s", row["id"])
    return "выполнено"


async def take_edits(session: str | None, text: str) -> str:
    """Сообщение человека в разговор: решения с прошлого хода — хвостом (нажатий агент не видит), а после
    «Поправить» старое действие superseded, правка — в промпт агенту."""
    told = await q("SELECT id, status FROM pending_actions WHERE session = %s AND status NOT IN ('pending', 'editing', 'superseded') "
                   "AND updated_at > (SELECT max(updated_at) FROM threads WHERE session = %s) ORDER BY id", session, session)
    if told:
        text += TOLD + ", ".join(f"#{r['id']} — {STATUS[r['status']]}" for r in told)
    rows = await q("UPDATE pending_actions SET status = 'superseded', updated_at = now() "
                   "WHERE session = %s AND status = 'editing' RETURNING *", session)
    for r in rows:
        text = (f"Человек просит поправить действие #{r['id']} ({r['tool']}: {r['summary']}). "
                f"Оно отменено. Если ещё нужно — предложи новое с учётом правки.\n\n{text}")
    return text


async def answer(t: dict, msg_id: int | None, text: str) -> str | None:
    """Ответ словами вместо кнопки: «да» одобряет, другой текст — правка, её заберёт take_edits.
    Относится к карточке, на которую ответили, а без реплая — к карточке последним сообщением
    разговора. Возвращает, что сказать человеку; None — сообщение идёт агенту."""
    import tg

    rows = await q("SELECT * FROM pending_actions WHERE session = %s ORDER BY id", t["session"])
    if (msg_id or max(t["msg_ids"], default=0)) not in {r["message_id"] for r in rows}:
        return None
    wait = [r for r in rows if r["status"] == "pending" and msg_id in (None, r["message_id"])]
    yes = text.strip(" .!").lower() == "да"
    if yes and len(wait) > 1:
        return f"Ждут {', '.join(f'#{r["id"]}' for r in wait)}. Ответь «да» на нужную карточку."
    row = await decide(wait[0]["id"], "approve" if yes else "edit") if len(wait) == 1 else None
    if not row:
        return None
    note = await execute(row) if yes else "заменено правкой"
    await tg.sync_card(row, note)
    return note if yes else None


def full(row: dict) -> str:
    p = row["payload"]  # сообщение в чат — словами: повод и текст, который уйдёт; остальное — как есть
    body = f"{(p.get('why') or '')[:900]}\n\n{p['text']}".strip() if p.get("text") else json.dumps(p, ensure_ascii=False, indent=1)
    return f"Действие #{row['id']} от {row['agent']}: {row['summary']}\n\n{body}"


def card(row: dict) -> str:
    return full(row)[:CARD]  # длиннее — только после правки человека в панели


# Заглушка для проверки цикла: исполнение — сообщение в ту же тему.
@gateway.tool("test", "Предложить тестовое действие: после одобрения человеком текст уйдёт в тему.",
              {"text": {"type": "string"}})
async def test_propose(ctx: dict, args: dict) -> dict:
    return await propose(ctx, "test_propose", {"text": str(args.get("text", ""))}, "тестовое действие")


async def _test_exec(row: dict) -> None:
    import tg
    await tg.post(row["agent"], row["thread_id"], f"Заглушка выполнила действие #{row['id']}: {row['payload']['text']}")

EXECUTORS["test_propose"] = _test_exec
