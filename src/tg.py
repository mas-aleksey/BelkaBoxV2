"""Telegram: у агента постоянная тема группы; ответ реплаем продолжает разговор того сообщения.

Группа — своя у воркспейса (`telegram.chat_id` в workspace.yaml), нет её — общая TG_CHAT_ID.

Ассистент (главный admin-воркспейса) — в личке владельца: без реплая сообщение идёт в последнюю
сессию, `/new` начинает новую, `/sessions` переключает. «Тема» у него — id чата владельца.
Группы нет вовсе — туда же пишут фоновые агенты, ответ им — реплаем.
"""

import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message,
                           ReactionTypeEmoji, ReplyParameters)
from dbos import DBOS

import actions
import render
import threads

CHAT = int(os.environ.get("TG_CHAT_ID") or 0)
USERS = [int(x) for x in os.environ.get("TG_ALLOWED_USER_ID", "").split(",") if x.strip()]
ALLOWED, OWNER = set(USERS), (USERS or [0])[0]
bot: Bot | None = None  # создаёт main.py; None — нет TG_BOT_TOKEN, коробка живёт в панели
dp = Dispatcher()
log = logging.getLogger("tg")


def chat_of(agent: str) -> int:
    """Группа воркспейса агента. ponytail: тема агента (topics) — номер в группе, где её открыли;
    дали воркспейсу свою группу — удалить строки topics его агентов, темы откроются заново."""
    import agents

    ws = agents.index().get(agent)
    return (ws and chat(ws)) or CHAT


def chat(ws: str) -> int | None:
    """Группа воркспейса; кривой workspace.yaml — общая группа, а не исключение в фильтре aiogram:
    оно оборвало бы разбор сообщения, и личка с ассистентом замолчала бы вместе с темами."""
    import agents

    try:
        return agents.workspace(ws)["chat"]
    except Exception as e:
        log.error("воркспейс %s: %s", ws, e)
        return None


def chats() -> set[int]:
    import agents

    return {CHAT} | {c for w in agents.workspaces() if (c := chat(w))}


async def open_topic(agent: str) -> int:
    return (await bot.create_forum_topic(chat_of(agent), agent[:128])).message_thread_id


def dest(agent: str, thread: int) -> dict:
    """Куда писать: личка владельца или тема в группе воркспейса агента.
    ponytail: id личного чата и номер темы не пересекаются только по величине (10 цифр против
    сотен); колонка chat в threads и pending_actions, когда личек станет больше одной."""
    return {"chat_id": thread} if thread == OWNER else {"chat_id": chat_of(agent), "message_thread_id": thread}


async def post(agent: str, thread: int, text: str, reply_to: int | None = None) -> list[int]:
    if not (bot and thread):  # нет Telegram или темы — ответ только в панели
        return []
    rp = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    ids = []
    for part in render.split(text) if text.strip() else []:
        html, kw = render.md(part), {"reply_parameters": rp, **dest(agent, thread)}
        try:
            m = await bot.send_message(text=html, parse_mode="HTML", **kw)
        except TelegramBadRequest as e:  # разметку не приняли — тот же текст без неё
            log.warning("ответ %s без разметки: %s", agent, e)
            m = await bot.send_message(text=render.plain(html), **kw)
        ids.append(m.message_id)
    return ids


async def send_file(agent: str, thread: int, f: Path, caption: str) -> None:
    """ponytail: номер сообщения в разговор не пишется, реплай на файл идёт в последний разговор темы."""
    await bot.send_document(document=FSInputFile(f), caption=caption or None, request_timeout=300, **dest(agent, thread))


VERDICTS = {"approve": "Одобрить", "edit": "Поправить", "reject": "Отклонить"}
DONE = {"edit": "ждёт правку: ответь реплаем на эту карточку", "reject": "отклонено"}


def keyboard(aid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t, callback_data=f"act:{v}:{aid}") for v, t in VERDICTS.items()]])


async def card(agent: str, thread: int, row: dict) -> int:
    return (await bot.send_message(text=actions.card(row), reply_markup=keyboard(row["id"]),
                                   **dest(agent, thread))).message_id


async def sync_card(row: dict, note: str | None = None) -> None:
    """Карточку после панели: новый текст с кнопками или итог без кнопок."""
    if row.get("message_id"):
        text = actions.card(row) + (f"\n\n— {note}" if note else "")
        try:
            # агент карточки и агент разговора — из одного воркспейса (CrossWorkspace) или это личка
            await bot.edit_message_text(text, chat_id=dest(row["agent"], row["thread_id"])["chat_id"],
                                        message_id=row["message_id"],
                                        reply_markup=None if note else keyboard(row["id"]))
        except Exception as e:  # «message is not modified» и удалённая карточка — не повод ронять панель
            log.warning("карточка #%s: %s", row["id"], e)


@dp.callback_query(F.data.startswith("act:"))
async def verdict(c: CallbackQuery) -> None:
    """Кнопка карточки. Второй клик и клик по решённому действию — тихо, без исполнения."""
    if c.from_user.id not in ALLOWED:
        await c.answer()
        return
    _, v, aid = c.data.split(":")
    row = await actions.decide(int(aid), v)
    if not row:
        await c.answer("Уже решено")
        return
    await c.answer()
    note = await actions.execute(row) if v == "approve" else DONE[v]
    await c.message.edit_text(f"{c.message.text}\n\n— {note}")  # без reply_markup — кнопки уходят


def mine(chat: int) -> list[str]:
    import agents

    return [n for n in agents.names() if chat_of(n) == chat]


BODY = (F.text & ~F.text.startswith("/")) | F.photo | F.document | F.video | F.audio | F.voice
ALBUM_WAIT = 1.5  # части альбома приходят отдельными сообщениями, почти разом
ALBUMS: dict[str, list[Message]] = {}


async def album(m: Message) -> list[Message]:
    """Все части альбома — первому пришедшему сообщению, остальным — пусто; не альбом — само сообщение."""
    if not m.media_group_id:
        return [m]
    parts = ALBUMS.setdefault(m.media_group_id, [])
    parts.append(m)
    if len(parts) > 1:
        return []
    await asyncio.sleep(ALBUM_WAIT)
    return sorted(ALBUMS.pop(m.media_group_id), key=lambda p: p.message_id)


async def hear(voice) -> str:
    """Голосовое → текст, сервис WHISPER_URL с API OpenAI; около 0,3 с на секунду речи."""
    form = aiohttp.FormData({"model": "Systran/faster-whisper-small"})
    form.add_field("file", await bot.download(voice), filename="voice.ogg")
    async with aiohttp.ClientSession(raise_for_status=True) as s, s.post(
            f"{os.environ['WHISPER_URL']}/v1/audio/transcriptions", data=form,
            headers={"Authorization": f"Bearer {os.environ['WHISPER_API_KEY']}"}) as r:
        if text := (await r.json())["text"].strip():
            return text
    raise ValueError("речи не слышно")


async def fetch(agent: str, m: Message) -> str | None:
    """Вложение сообщения → путь, как его видит агент."""
    import agents

    if not (f := m.document or m.video or m.audio or (m.photo and m.photo[-1])):
        return None
    src = (await bot.get_file(f.file_id)).file_path
    dst, path = agents.upload(agents.load(agent)["workspace"], f"{m.message_id}-{getattr(f, 'file_name', None) or Path(src).name}")
    await bot.download_file(src, dst)
    return path


async def take(agent: str, t: dict | None, reply_to: int | None, m: Message) -> None:
    """Сообщение человека — агенту: текст или подпись, расшифровка голосового, пути вложений. Ждёт карточка — ответ ей."""
    if not (parts := await album(m)):
        return
    try:
        text = f"[голосовое] {await hear(m.voice)}" if m.voice else "\n".join(filter(None, (p.text or p.caption for p in parts)))
        files = "\n".join(filter(None, [await fetch(agent, p) for p in parts]))
    except Exception as e:  # только тип: в тексте ошибки загрузки бывает адрес с токеном бота
        log.warning("вложение %s: %s", m.message_id, type(e).__name__)
        await m.reply("Не смог расшифровать голосовое. Пришли текстом." if m.voice else
                      "Не смог забрать файл. Telegram отдаёт боту файлы до 20 МБ, больше — через панель.")
        return
    text = "\n\n".join(filter(None, (text, files)))
    if t:
        if note := await actions.answer(t, reply_to, text):
            await m.reply(note)
            return
        await threads.add_msgs(t["id"], [p.message_id for p in parts])
    if m.quote:
        text = f"Цитата из сообщения: «{m.quote.text}»\n\n{text}"
    await route(agent, text, t and t["id"], m)


@dp.message(lambda m: m.chat.id in chats(), F.message_thread_id, BODY)
async def reply(m: Message) -> None:
    if m.from_user.id not in ALLOWED:
        return
    r = m.reply_to_message  # без реплая в теме это служебное «тема создана»
    to = r.message_id if r and r.message_id != m.message_thread_id else None
    if not (t := await threads.find(m.message_thread_id, to, mine(m.chat.id))):
        await m.reply("Эта тема не связана с агентом.")
        return
    await take(t["agent"], t, to, m)


async def route(agent: str, text: str, tid: int | None, m: Message) -> None:
    """Чат-агенту — в живой процесс (live), остальным — прогон через очередь DBOS."""
    import agents
    import flows
    import live

    if live.is_chat(agents.load(agent)):
        tid = await live.send(agent, text, tid, m.message_id)
        if ahead := len(live.chat_of(tid).turns) - 1:  # последнее — само это сообщение
            await m.reply(f"⏳ в очереди, впереди {ahead}")
    else:
        await flows.enqueue(agent, text, tid, m.message_id, wf_id=f"tg-{m.chat.id}-{m.message_id}")


@dp.message(lambda m: m.chat.id in chats(), Command("run"))
async def run_now(m: Message, command: CommandObject) -> None:
    """`/run <агент>` — прогон вне расписания, как по cron; только агенты воркспейса этой группы."""
    import flows

    if m.from_user.id not in ALLOWED:
        return
    name, here = (command.args or "").strip(), mine(m.chat.id)
    if name not in here:
        await m.reply(f"Агенты: {', '.join(here)}")
        return
    await DBOS.start_workflow_async(flows.scheduled, datetime.now(), name)
    await m.reply(f"{name}: запущен")


@dp.message(lambda m: m.chat.id in chats() or m.chat.id == OWNER, Command("stop"))
async def stop(m: Message) -> None:
    """`/stop` — как «Остановить» в панели: прогон фонового агента или ход разговора, а без хода — фоновые задачи (реплаем — того сообщения, иначе последнего); очередь идёт дальше."""
    import flows
    import live

    if m.from_user.id not in ALLOWED:
        return
    r = m.reply_to_message
    if m.chat.id == OWNER:
        t = await threads.latest(OWNER, r.message_id if r else None, assistant() or "")
    else:
        t = await threads.find(m.message_thread_id or 0, r.message_id if r and r.message_id != m.message_thread_id else None,
                               mine(m.chat.id))
    await m.reply("⏹ останавливаю" if t and (flows.stop(t["agent"], t["id"]) or await live.interrupt(t["id"])) else "Нечего останавливать.")


def assistant() -> str | None:
    import agents

    return next((n for n, c in agents.configs().items() if c["dm"]), None)


DM = (F.chat.type == "private", F.chat.id == OWNER)


@dp.message(*DM, Command("new"))
async def dm_new(m: Message) -> None:
    if name := assistant():
        await threads.save(None, name, OWNER, None, "new")  # пустой разговор — последний, туда и пойдёт следующее
        await m.answer("Новая сессия. Пиши.")


@dp.message(*DM, Command("sessions"))
async def dm_sessions(m: Message) -> None:
    import web

    rows = await actions.q("SELECT id, agent, session, title, updated_at FROM threads WHERE thread_id = %s AND agent = %s "
                           "ORDER BY updated_at DESC LIMIT 10", OWNER, assistant())
    kb = []
    for i, r in enumerate(rows):
        label = (r["title"] or web.title(r["agent"], r["session"]))[:40]
        kb.append([InlineKeyboardButton(text=("✓ " if i == 0 else "") + f"{r['updated_at']:%d.%m %H:%M} {label}",
                                        callback_data=f"ses:{r['id']}")])
    await m.answer("Сессии, последняя сверху:" if kb else "Сессий нет.",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=kb) if kb else None)


@dp.callback_query(F.data.startswith("ses:"))
async def dm_switch(c: CallbackQuery) -> None:
    if c.from_user.id != OWNER:
        return await c.answer()
    await actions.q("UPDATE threads SET updated_at = now() WHERE id = %s AND thread_id = %s",
                    int(c.data[4:]), OWNER)
    await c.answer("Переключено")
    await c.message.edit_reply_markup(reply_markup=None)


@dp.message(*DM, BODY)
async def dm(m: Message) -> None:
    """Реплай — в сессию того сообщения, иначе в последнюю; разговоров нет — новый."""
    if not (name := assistant()):
        await m.answer("Ассистента нет: нужен воркспейс с admin: true и main.")
        return
    await m.react([ReactionTypeEmoji(emoji="👀")])
    to = m.reply_to_message and m.reply_to_message.message_id
    t = await threads.latest(OWNER, to, name)
    await take(t["agent"] if t else name, t, to, m)
