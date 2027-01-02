"""Gateway и браузер агента: токен прогона, протокол MCP, видимость инструментов, CDP до Chromium через контейнер, окно и сон."""

import asyncio
import json

import aiohttp
from aiohttp import web

import box
from box import BOXES, GATEWAY, PANEL, agent, tool, until

import agents
import browser
import gateway

DOMAINS = "permissions: {browser: {allowed_domains: [%s]}}\n"
agent("w", "parcels", DOMAINS % "dhl.com, '*.dhl.com'")
agent("w", "shop", DOMAINS % "'*'")
agent("w", "bare")
agent("w", "guest", "permissions: {browser: {shared: true}}\n")
box.write("w/workspace.yaml", "main: {permissions: {browser: {allowed_domains: [w.dev]}}}\n")
agent("n", "alone", "permissions: {browser: {shared: true}}\n")
box.write("n/workspace.yaml", "main: {}\n")

# В «контейнере» нет systemd и socat: socat — настоящая труба до порта, systemctl только запоминает команду.
for name, text in {"systemctl": 'echo "$*" >>"$(dirname "$0")/units"', "socat": '''exec python3 -c '
import os, socket, sys, threading
s = socket.create_connection(sys.argv[1].split(",")[0].split(":")[1:])
def pipe(read, write):
    while d := read(65536):
        write(d)
    os._exit(0)
threading.Thread(target=pipe, args=(lambda n: os.read(0, n), s.sendall)).start()
pipe(s.recv, lambda d: os.write(1, d))
' "$2"'''}.items():
    (box.BIN / name).write_text(f"#!/bin/sh\n{text}\n")
    (box.BIN / name).chmod(0o755)


async def rpc(token, method, params=None, status=200, **kw):
    async with aiohttp.ClientSession() as s, s.post(f"{GATEWAY}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}, **kw},
                                                    headers={"Authorization": f"Bearer {token}"}) as r:
        assert r.status == status, (method, r.status)
        return await r.json()


async def protocol():
    await rpc("x", "tools/list", status=401)
    bare, mail = gateway.issue("bare", {}), gateway.issue("m", {"mail": {}})
    assert (await rpc(bare, "initialize", {"protocolVersion": "2025-06-18"}))["result"]["capabilities"] == {"tools": {}}
    assert (await rpc(bare, "нет такого"))["error"]["code"] == -32601
    async with aiohttp.ClientSession() as s, s.post(f"{GATEWAY}/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                                                    headers={"Authorization": f"Bearer {bare}"}) as r:
        assert r.status == 202  # уведомление ответа не ждёт
    # Инструменты раздела видны и вызываются только с правом на него.
    names = [[t["name"] for t in (await rpc(t, "tools/list"))["result"]["tools"]] for t in (bare, mail)]
    assert names[0] == ["whoami", "send_file"] and "read_message" in names[1] and "list_chats" not in names[1], names
    err, text = await tool(bare, "read_message", account="gmail")
    assert err and "PermissionDenied" in text, text
    err, text = await tool(mail, "whoami")
    me = json.loads(text)
    assert me["agent"] == "m" and me["tools"]["всем"] == ["whoami", "send_file"] and set(me["tools"]) == {"всем", "mail"}, me
    gateway.revoke(mail)
    await rpc(mail, "tools/list", status=401)


async def version(req):
    assert req.host == "localhost"  # чужой Host Chromium отвергает
    return web.json_response({"webSocketDebuggerUrl": "ws://localhost/devtools/browser/abc"})


async def devtools(req):
    ws = web.WebSocketResponse()
    await ws.prepare(req)
    async for m in ws:
        await ws.send_str("echo " + m.data)
    return ws


async def vnc(r, w):
    w.write(b"RFB 003.008\n" + await r.read(100))


def settings(name):
    return (box.TMP / f"rootfs/browser-{name}/etc/browser.env").read_text()


async def chromium():
    await box._serve(browser.CDP, web.get("/json/version", version), web.get("/devtools/{tail:.*}", devtools))
    await asyncio.start_server(vnc, "127.0.0.1", browser.VNC)
    bare, tok = gateway.issue("bare", {}), gateway.issue("parcels", {"browser": {}})
    async with aiohttp.ClientSession() as s:
        async def get(token):
            async with s.get(f"{GATEWAY}/cdp/{token}/json/version/") as r:
                return r.status, r.status == 200 and await r.json()

        assert (await get(bare))[0] == 401 and not [n for n in BOXES if n.startswith("browser-")]
        # Браузер поднимается с приходом агента: свой контейнер, домены — правилами, адрес вебсокета — через Gateway.
        assert await get(tok) == (200, {"webSocketDebuggerUrl": f"ws://{GATEWAY[7:]}/cdp/{tok}/devtools/browser/abc"})
        assert 'RULES="MAP * ~NOTFOUND , EXCLUDE dhl.com , EXCLUDE *.dhl.com"' in settings("parcels"), settings("parcels")
        try:
            await s.ws_connect(f"{GATEWAY}/cdp/{tok}/devtools/..%2Fjson%2Fnew")
            raise AssertionError("обход ../ прошёл")
        except aiohttp.WSServerHandshakeError as e:
            assert e.status == 400, e.status
        ws = await s.ws_connect(f"{GATEWAY}/cdp/{tok}/devtools/browser/abc")
        await ws.send_str("hi")
        assert await ws.receive_str() == "echo hi"

        # Окно браузера в панели — только со своей страницы и только у агента с браузером.
        window = lambda name, origin: s.ws_connect(f"{PANEL}/{name}/browser/websockify", origin=origin)
        for name, origin, status in (("shop", "https://evil.example", 403), ("bare", PANEL, 404)):
            try:
                await window(name, origin)
                raise AssertionError(name)
            except aiohttp.WSServerHandshakeError as e:
                assert e.status == status, (name, e.status)
        view = await window("shop", PANEL)
        await view.send_bytes(b"hello")
        got = b""
        while len(got) < 17:
            got += await view.receive_bytes()
        assert got == b"RFB 003.008\nhello" and 'RULES=""' in settings("shop")
        await view.close()

        # shared — браузер главного: его контейнер, профиль и домены, своего нет.
        guest = gateway.issue("guest", {"browser": {}})
        assert (await get(guest))[0] == 200 and "EXCLUDE w.dev" in settings("w")
        assert "browser-w" in BOXES and "browser-guest" not in BOXES and (agents.WS / "w/browser/w").is_dir()

        # Засыпает только тот, у кого нет подключений и вышел срок; конец прогона рвёт его подключение.
        browser.TTL["browser-parcels"] = 0
        await browser.sleep_idle()
        assert {"browser-parcels", "browser-shop"} <= set(BOXES)
        gateway.revoke(tok)
        assert (await ws.receive()).type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
        assert (await get(tok))[0] == 401
        await until(lambda: not browser.OPEN["browser-parcels"])
        await browser.sleep_idle()
        assert "browser-parcels" not in BOXES and "browser-shop" in BOXES
        assert (box.BIN / "units").read_text().split("\n")[-2] == "stop chromium"  # профиль дописан до удаления


def shared():
    try:
        agents.load("alone")
        raise AssertionError("общий браузер, а у главного его нет")
    except ValueError as e:
        assert "у главного" in str(e), e


def domains():
    assert browser.rules(["*"]) == "" and browser.rules([]) == "MAP * ~NOTFOUND"
    try:
        browser.rules(["evil.com , EXCLUDE a.dhl.com"])  # запятая дописала бы своё правило
        raise AssertionError("правило в шаблоне прошло")
    except ValueError:
        pass


async def test():
    domains()
    shared()
    await box.start()
    await protocol()
    await chromium()

box.run(test)
