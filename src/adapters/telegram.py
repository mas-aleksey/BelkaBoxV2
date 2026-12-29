"""Telegram человека (аккаунт, не бот) через сервис TELEGRAM_URL: читать чаты, предложить сообщение.

Ключ — `TELEGRAM_<АГЕНТ>_KEY` в keys.env воркспейса, какие чаты он открывает — решает сервис.
ponytail: сервис вне коробки, временно; свой вход в Telegram заменит только `_api`.
"""

import asyncio
import json
import os
import urllib.parse
import urllib.request

import actions
import gateway

URL = os.environ.get("TELEGRAM_URL", "")


def _api(agent: str, path: str, data: dict | None = None):
    r = urllib.request.Request(URL + path, data=json.dumps(data).encode() if data else None, headers={
        "Authorization": "Bearer " + gateway.key(agent, "TELEGRAM"), "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=90) as x:  # сервис до минуты ждёт расшифровку голосовых
        return json.load(x)


@gateway.tool("telegram", "Сообщения чата Telegram человека, прочитанными не помечаются. out — написал сам человек, t — unix-время.",
              {"chat": {"type": "integer"}, "limit": {"type": "integer", "description": "по умолчанию 50"},
               "min_id": {"type": "integer", "description": "только новее этого id"}, "search": {"type": "string"}})
async def read_telegram(ctx: dict, args: dict) -> list:
    q = {"limit": args.get("limit") or 50, **{k: args[k] for k in ("min_id", "search") if args.get(k)}}
    return await asyncio.to_thread(_api, ctx["agent"], f"/messages/{int(args['chat'])}?{urllib.parse.urlencode(q)}")


@gateway.tool("telegram", "Предложить сообщение в чат Telegram от имени человека. Уйдёт только после его «да».",
              {"chat": {"type": "integer"}, "text": {"type": "string"},
               "reply_to": {"type": "integer", "description": "id сообщения с вопросом: если человек ответил на него сам, карточка снимется"},
               "why": {"type": "string", "description": "человеку, в чат не уходит: кто и что спросил, почему такой ответ"}})
async def propose_telegram(ctx: dict, args: dict) -> dict:
    p = {"chat": int(args["chat"]), "text": args["text"].strip(), "why": args.get("why") or "", "reply_to": int(args.get("reply_to") or 0)}
    last = await asyncio.to_thread(_api, ctx["agent"], f"/messages/{p['chat']}?limit=1")
    return await actions.propose(ctx, "send_telegram", p, f"в Telegram → {last[0]['chat'] if last else p['chat']}")


def _replies(agent: str, p: dict) -> list[str]:
    """Что человек написал после вопроса reply_to: в личке — всё, в группе (id < 0) — только ответ на вопрос."""
    if not p.get("reply_to"):
        return []
    return [m.get("text") or "" for m in _api(agent, f"/messages/{p['chat']}?limit=50&min_id={p['reply_to']}")
            if m["out"] and (p["chat"] > 0 or m.get("reply_to") == p["reply_to"])]


async def _send(row: dict) -> None:
    p = row["payload"]
    await asyncio.to_thread(_api, row["agent"], f"/send/{p['chat']}", {"text": p["text"]})

actions.EXECUTORS["send_telegram"] = _send
actions.REPLIES["send_telegram"] = _replies
