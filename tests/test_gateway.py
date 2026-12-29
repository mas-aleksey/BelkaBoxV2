"""Gateway без сети наружу: python3 tests/test_gateway.py. Токен, список инструментов, права."""

import asyncio
import json
import sys
import types
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import gateway  # noqa: E402


@gateway.tool("mail", "тестовый инструмент с правами")
async def read_box(ctx, args):
    gateway.require(ctx, "mail", "accounts", args["box"])
    return {"ok": args["box"]}


async def main():
    c = TestClient(TestServer(gateway.app()))
    await c.start_server()

    async def rpc(token, method, params=None, id=1):
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}},
                         headers={"Authorization": f"Bearer {token}"})
        return r.status, (await r.json()) if r.status != 202 else None

    # Чужой токен — 401.
    assert (await rpc("x", "tools/list"))[0] == 401
    bare = gateway.issue("bare", {})
    box = gateway.issue("box", {"mail": {"accounts": ["gmail", "work-*"]}})
    s, r = await rpc(bare, "initialize", {"protocolVersion": "2025-06-18"})
    assert r["result"]["capabilities"] == {"tools": {}}, r
    # Уведомление — 202 без тела.
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                     headers={"Authorization": f"Bearer {bare}"})
    assert r.status == 202
    # Без раздела mail инструмент не виден и не вызывается.
    assert [t["name"] for t in (await rpc(bare, "tools/list"))[1]["result"]["tools"]] == ["whoami"]
    s, r = await rpc(bare, "tools/call", {"name": "read_box", "arguments": {"box": "gmail"}})
    assert "PermissionDenied" in r["error"]["message"], r
    # С разделом — шаблоны: gmail и work-* можно, acme нельзя.
    names = [t["name"] for t in (await rpc(box, "tools/list"))[1]["result"]["tools"]]
    assert names == ["whoami", "read_box"], names
    for b, ok in (("gmail", True), ("work-1", True), ("acme", False)):
        r = (await rpc(box, "tools/call", {"name": "read_box", "arguments": {"box": b}}))[1]["result"]
        assert bool(r.get("isError")) != ok, (b, r)
    r = (await rpc(box, "tools/call", {"name": "whoami"}))[1]["result"]
    me = json.loads(r["content"][0]["text"])
    assert me["agent"] == "box" and me["tools"] == {"всем": ["whoami"], "mail": ["read_box"]}, me
    # Отозванный токен — 401.
    gateway.revoke(box)
    assert (await rpc(box, "tools/list"))[0] == 401
    await c.close()
    await browser()
    print("ok")


class Pipe:
    """Вместо Incus.spawn: поток socat — обычное соединение с localhost."""
    def __init__(self, r, w):
        self.r, self.w = r, w

    async def write(self, data):
        self.w.write(data)

    async def chunks(self):
        while data := await self.r.read(65536):
            yield data

    async def kill(self):
        self.w.close()


async def browser():
    """CDP-прокси: браузер — агента из токена, адрес вебсокета — через прокси, отзыв рвёт сокет; сон — без подключений."""
    import aiohttp
    from aiohttp import web

    b = gateway.browser
    kept, killed = [], []

    async def version(req):
        assert req.host == "localhost"  # чужой Host Chromium отвергает
        return web.json_response({"webSocketDebuggerUrl": "ws://localhost/devtools/browser/abc"})

    async def devtools(req):
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        async for m in ws:
            await ws.send_str("echo " + m.data)
        return ws

    up = web.Application()
    up.router.add_get("/json/version", version)
    up.router.add_get("/devtools/{tail:.*}", devtools)
    upc = TestClient(TestServer(up))
    await upc.start_server()

    async def ensure(agent):
        kept.append(agent)
        return f"browser-{agent}"

    class Inc:
        async def spawn(self, box, cmd, env, cwd):
            return Pipe(*await asyncio.open_connection("127.0.0.1", upc.port))

        async def names(self):
            return ["keep-x", "browser-shop", "browser-parcels"]

        async def exec(self, *a):
            return 0, "", ""

        async def kill(self, box):
            killed.append(box)

    sys.modules["incus"] = types.SimpleNamespace(Incus=Inc)
    b.INC, b.ensure = Inc(), ensure
    c = TestClient(TestServer(gateway.app()))
    await c.start_server()
    nob = gateway.issue("bare", {})
    tok = gateway.issue("parcels", {"browser": {"allowed_domains": ["dhl.com", "*.dhl.com"]}})
    assert (await c.get(f"/cdp/{nob}/json/version")).status == 401
    info = await (await c.get(f"/cdp/{tok}/json/version/")).json()
    assert info["webSocketDebuggerUrl"].endswith(f"/cdp/{tok}/devtools/browser/abc"), info
    assert set(kept) == {"parcels"}, kept
    try:
        await c.ws_connect(f"/cdp/{tok}/devtools/..%2Fjson%2Fnew")
        raise AssertionError("обход ../ прошёл")
    except aiohttp.WSServerHandshakeError as e:
        assert e.status == 400, e.status
    ws = await c.ws_connect(f"/cdp/{tok}/devtools/browser/abc")
    await ws.send_str("hi")
    assert (await ws.receive_str()) == "echo hi"
    b.TTL["browser-parcels"] = 0  # у browser-shop срок по умолчанию — не уснёт
    await b.sleep_idle()
    assert not killed, "усыпил с открытым подключением"
    gateway.revoke(tok)
    assert (await ws.receive()).type in (gateway.aiohttp.WSMsgType.CLOSE, gateway.aiohttp.WSMsgType.CLOSED)
    assert (await c.get(f"/cdp/{tok}/json/version")).status == 401
    for _ in range(50):
        if not b.OPEN["browser-parcels"]:
            break
        await asyncio.sleep(0.1)
    await b.sleep_idle()
    assert killed == ["browser-parcels"], killed
    await c.close()
    await upc.close()
    # Домены → правила резолвера; шаблон с запятой дописал бы своё правило.
    assert b.rules(["*"]) == "" and b.rules([]) == "MAP * ~NOTFOUND"
    assert b.rules(["dhl.com", "*.dhl.com"]) == "MAP * ~NOTFOUND , EXCLUDE dhl.com , EXCLUDE *.dhl.com"
    try:
        b.rules(["evil.com , EXCLUDE a.dhl.com"])
        raise AssertionError("правило в шаблоне прошло")
    except ValueError:
        pass


asyncio.run(main())
