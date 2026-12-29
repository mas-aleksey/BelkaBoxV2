"""Пачка от имени человека: читать API, предложить сообщение. Токен — `PACHCA_<АГЕНТ>_KEY` в keys.env воркспейса."""

import asyncio
import http.client
import json
import threading

import actions
import gateway

LOCK = threading.Lock()
CONN: http.client.HTTPSConnection | None = None


def _connect() -> http.client.HTTPSConnection:
    """Около половины новых соединений с api.pachca.com виснет на SYN, а установленное работает:
    connect — с коротким таймаутом и повторами, соединение — одно на процесс."""
    for n in range(10):
        c = http.client.HTTPSConnection("api.pachca.com", timeout=3)
        try:
            c.connect()
            c.sock.settimeout(15)
            return c
        except OSError:
            c.close()
    raise ConnectionError("Пачка: соединение не устанавливается")


def _api(agent: str, path: str, data: dict | None = None):
    """Чтение при обрыве повторяется. Отправка — только если сервер закрыл простаивавшее соединение
    и запроса не принял; таймаут отправки не повторяется: сообщение могло уйти."""
    global CONN
    head = {"Authorization": "Bearer " + gateway.key(agent, "PACHCA"), "Content-Type": "application/json"}
    with LOCK:
        for n in range(3):
            CONN = CONN or _connect()
            try:
                CONN.request("POST" if data else "GET", "/api/shared/v1" + path, json.dumps(data) if data else None, head)
                r = CONN.getresponse()
                body = r.read()
                break
            except (OSError, http.client.HTTPException) as e:
                CONN.close()
                CONN = None
                if data and not isinstance(e, (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError)):
                    raise RuntimeError("Пачка не ответила, сообщение могло уйти — проверь чат") from e
                if n == 2:
                    raise
    if r.status >= 400:
        raise RuntimeError(f"Пачка: HTTP {r.status} {body[:300].decode(errors='replace')}")
    return json.loads(body)["data"]


@gateway.tool("pachca", "GET к API Пачки от имени человека, ответ — поле data. Пути: /profile, /chats?per=50, "
              "/messages?chat_id=…&per=50, /messages/<id>, /threads/<id>, /users/<id>.", {"path": {"type": "string"}})
async def read_pachca(ctx: dict, args: dict):
    return await asyncio.to_thread(_api, ctx["agent"], args["path"])


def _title(agent: str, p: dict) -> str:
    """Куда уйдёт, словами — по данным Пачки, а не со слов модели."""
    get = lambda path: _api(agent, path)
    if p["thread"]:
        t = get(f"/threads/{p['thread']}")
        return f"{get(f'/chats/{t["message_chat_id"]}')['name']}, тред «{get(f'/messages/{t["message_id"]}')['content'][:60]}»"
    c = get(f"/chats/{p['chat']}")
    if not c["personal"]:
        return c["name"]
    me = get("/profile")["id"]
    u = get(f"/users/{next((x for x in c['member_ids'] if x != me), me)}")
    return f"{u['first_name']} {u['last_name']}, личка"


@gateway.tool("pachca", "Предложить сообщение в Пачку от имени человека: в чат chat или в тред thread. Уйдёт только после его «да».",
              {"chat": {"type": "integer"}, "thread": {"type": "integer", "description": "id треда, тогда chat не нужен"},
               "reply_to": {"type": "integer", "description": "id сообщения с вопросом, и в треде тоже: если человек ответил на него сам, карточка снимется"}, "text": {"type": "string"},
               "why": {"type": "string", "description": "человеку, в чат не уходит: кто и что спросил, почему такой ответ"}})
async def propose_pachca(ctx: dict, args: dict) -> dict:
    p = {k: int(args.get(k) or 0) for k in ("chat", "thread", "reply_to")}
    p |= {"text": args["text"].strip(), "why": args.get("why") or ""}
    return await actions.propose(ctx, "send_pachca", p, f"в Пачку → {await asyncio.to_thread(_title, ctx['agent'], p)}")


def _replies(agent: str, p: dict) -> list[str]:
    """Что человек написал после вопроса reply_to: в треде и личке — всё, в общем чате — ответ на вопрос
    или в треде под ним: остальное там может быть о другом."""
    if not p["reply_to"]:
        return []
    get = lambda path: _api(agent, path)
    me = get("/profile")["id"]
    mine = lambda chat: [m for m in get(f"/messages?chat_id={chat}&per=50") if m["user_id"] == me and m["id"] > p["reply_to"]]
    if p["thread"]:
        out = mine(get(f"/threads/{p['thread']}")["chat_id"])
    else:
        out = mine(p["chat"])
        if not get(f"/chats/{p['chat']}")["personal"]:
            t = get(f"/messages/{p['reply_to']}").get("thread")
            out = [m for m in out if m.get("parent_message_id") == p["reply_to"]] + (mine(t["chat_id"]) if t else [])
    return [m.get("content") or "" for m in out]


async def _send(row: dict) -> None:
    p = row["payload"]
    m = {"entity_type": "thread" if p["thread"] else "discussion", "entity_id": p["thread"] or p["chat"], "content": p["text"]}
    if p["reply_to"] and not p["thread"]:
        m["parent_message_id"] = p["reply_to"]
    await asyncio.to_thread(_api, row["agent"], "/messages", {"message": m})

actions.EXECUTORS["send_pachca"] = _send
actions.REPLIES["send_pachca"] = _replies
