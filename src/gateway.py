"""MCP Gateway: инструменты агентам в LXC. Секреты остаются здесь, агент видит только вызовы.

MCP Streamable HTTP без SSE: на каждый POST — один JSON-ответ. Тот же JSON-RPC зовёт
`preflight.py` без модели. Доступ — токен прогона (`Authorization: Bearer`), он выдаётся
перед стартом контейнера и отзывается в конце прогона. Права — `permissions` из `agent.yaml`
копии оркестратора: агент свой файл видит, но поправить не может.
"""

import asyncio
import fnmatch
import json
import logging
import re
import secrets

import aiohttp
from aiohttp import web

import browser

log = logging.getLogger("gateway")
audit = logging.getLogger("audit")
PORT = 8446
# ponytail: токены в памяти процесса — рестарт оркестратора убивает и прогоны, DBOS повторит их с новыми
RUNS: dict[str, dict] = {}
TOOLS: dict[str, dict] = {}


class Denied(Exception):
    pass


def issue(agent: str, perms: dict) -> str:
    token = secrets.token_urlsafe(32)
    RUNS[token] = {"agent": agent, "perms": perms}
    return token


def revoke(token: str) -> list[int]:
    """Отзыв токена; возвращает id действий, предложенных за прогон."""
    ctx = RUNS.pop(token, None) or {}
    for ws in ctx.get("ws", []):  # браузер агента — только на время прогона
        asyncio.ensure_future(ws.close())
    return ctx.get("actions", [])


def take(token: str) -> list[int]:
    """id действий, предложенных за ход: живой процесс разговора (live.py) держит токен, пока жив."""
    return RUNS.get(token, {}).pop("actions", [])


def require(ctx: dict, section: str, key: str, value: str) -> None:
    """Значение должно подойти под один из шаблонов `permissions.<section>.<key>`."""
    pats = (ctx["perms"].get(section) or {}).get(key) or []
    if not any(fnmatch.fnmatchcase(str(value), str(p)) for p in pats):
        audit.warning("отказ %s: %s.%s = %r", ctx["agent"], section, key, value)
        raise Denied(f"PermissionDenied: {section}.{key} в agent.yaml не разрешает {value!r}")


def key(agent: str, service: str) -> str:
    """Ключ агента к внешнему сервису — `<СЕРВИС>_<АГЕНТ>_KEY` в keys.env его воркспейса. Нет ключа — нет доступа."""
    import agents  # agents импортирует gateway

    name = f"{service}_{agent}_KEY".upper().replace("-", "_")
    if not (value := agents.keys(agents.index()[agent]).get(name)):
        raise Denied(f"PermissionDenied: в keys.env воркспейса нет {name}")
    return value


def tool(section: str | None, description: str, props: dict | None = None):
    """Инструмент виден агенту, если в его permissions есть section (None — всем)."""
    def wrap(fn):
        TOOLS[fn.__name__] = {"section": section, "fn": fn, "spec": {
            "name": fn.__name__, "description": description,
            "inputSchema": {"type": "object", "properties": props or {}}}}
        return fn
    return wrap


@tool(None, "Кто я: имя агента, его права и инструменты Gateway по разделам. Не для проверки связи по слову «ping».")
async def whoami(ctx: dict, args: dict) -> dict:
    """Раздел без настроек (у главного агента workspace — {}) выдан целиком: его инструменты рядом,
    иначе модель читает пустой раздел как «прав нет»."""
    tools: dict[str, list[str]] = {}
    for n, t in visible(ctx).items():
        tools.setdefault(t["section"] or "всем", []).append(n)
    return {"agent": ctx["agent"], "permissions": ctx["perms"], "tools": tools}


def visible(ctx: dict) -> dict:
    return {n: t for n, t in TOOLS.items() if t["section"] is None or t["section"] in ctx["perms"]}


async def call(ctx: dict, method: str, params: dict) -> dict:
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "belkaboxv2", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [t["spec"] for t in visible(ctx).values()]}
    if method == "tools/call":
        t = visible(ctx).get(params.get("name"))
        if not t:
            audit.warning("отказ %s: нет инструмента %r", ctx["agent"], params.get("name"))
            raise Denied(f"PermissionDenied: инструмент {params.get('name')!r} агенту не выдан")
        try:
            out = await t["fn"](ctx, params.get("arguments") or {})
        except Denied as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except Exception as e:  # сбой сервера почты и т. п. — агенту текстом, а не 500
            log.exception("%s: %s", ctx["agent"], params.get("name"))
            return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}]}
    raise LookupError(method)


async def handle(req: web.Request) -> web.Response:
    ctx = RUNS.get(req.headers.get("Authorization", "").removeprefix("Bearer "))
    if not ctx:
        return web.json_response({"error": "unknown run token"}, status=401)
    msg = await req.json()
    if "id" not in msg:  # уведомление, ответа не ждут
        return web.Response(status=202)
    r = {"jsonrpc": "2.0", "id": msg["id"]}
    try:
        r["result"] = await call(ctx, msg.get("method", ""), msg.get("params") or {})
    except LookupError as e:
        r["error"] = {"code": -32601, "message": f"нет метода {e}"}
    except Denied as e:
        r["error"] = {"code": -32003, "message": str(e)}
    return web.json_response(r)


def browser_ctx(req: web.Request) -> dict:
    """Прогон по токену в пути: браузер — его агента (browser.py)."""
    ctx = RUNS.get(req.match_info["token"])
    if not ctx or "browser" not in ctx["perms"]:
        raise web.HTTPUnauthorized(text="unknown run token or no permissions.browser")
    return ctx


async def cdp_version(req: web.Request) -> web.Response:
    """Playwright `connect_over_cdp`: адрес вебсокета — через этот же прокси и с токеном прогона."""
    async with browser.cdp(browser_ctx(req)["agent"]) as s, s.get("/json/version") as r:
        info = await r.json(content_type=None)
    tail = info["webSocketDebuggerUrl"].split("/devtools/", 1)[1]
    info["webSocketDebuggerUrl"] = f"ws://{req.host}/cdp/{req.match_info['token']}/devtools/{tail}"
    return web.json_response(info)


async def cdp_ws(req: web.Request) -> web.WebSocketResponse:
    """Вебсокет CDP агента ↔ браузер. Закрывается с отзывом токена (revoke)."""
    ctx = browser_ctx(req)
    if not re.fullmatch(r"(browser|page)/[A-Za-z0-9-]+", req.match_info["tail"]):
        raise web.HTTPBadRequest(text="bad devtools path")
    ws = web.WebSocketResponse(max_msg_size=0)
    await ws.prepare(req)
    if RUNS.get(req.match_info["token"]) is not ctx:  # revoke успел во время рукопожатия
        await ws.close()
        return ws
    audit.info("браузер: %s", ctx["agent"])
    ctx.setdefault("ws", []).append(ws)

    async def relay(a, b):
        async for m in a:
            await (b.send_str(m.data) if m.type == aiohttp.WSMsgType.TEXT else b.send_bytes(m.data))
        await b.close()

    try:
        async with (browser.cdp(ctx["agent"]) as s,
                    s.ws_connect(f"/devtools/{req.match_info['tail']}", max_msg_size=0) as u):
            await asyncio.gather(relay(ws, u), relay(u, ws), return_exceptions=True)
    finally:
        await ws.close()
    return ws


def app() -> web.Application:
    a = web.Application()
    a.router.add_post("/mcp", handle)
    a.router.add_get("/cdp/{token}/json/version{_:/?}", cdp_version)  # Playwright шлёт со слэшем
    a.router.add_get("/cdp/{token}/devtools/{tail:.*}", cdp_ws)
    return a


async def start() -> None:
    runner = web.AppRunner(app(), access_log=None)  # токен прогона в пути /cdp/ — не в лог
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("gateway на :%s", PORT)
