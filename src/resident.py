"""Постоянный контейнер ассистента: claude запускается в нём, а не в LXC.

Зачем отдельно: ассистенту нужен хостовой docker.sock, а LXC проекта Incus его не получают —
сертификат оркестратора ограничен. Контейнер поднимает compose, у оркестратора сокета нет:
он только просит выполнить команду по HTTP с токеном (`RESIDENT_TOKEN`).

Сервер: `python3 resident.py` в контейнере ассистента. Клиент — spawn: живой процесс разговора
по websocket, как Incus.spawn.
Протокол /spawn: первое сообщение — JSON {cmd, env, cwd}; дальше от клиента BINARY — в stdin,
текст «close» — EOF, «kill» — SIGKILL; от сервера BINARY — stdout, последним — текст JSON
{rc, err}. Обрыв websocket — процесс убивается: он жил только для этого клиента.
"""

import asyncio
import hmac
import json
import os

import aiohttp
from aiohttp import WSMsgType, web

PORT = 9318
URL = os.environ.get("RESIDENT_URL", f"http://assistant:{PORT}")


def auth() -> dict:
    return {"Authorization": f"Bearer {os.environ['RESIDENT_TOKEN']}"}


async def spawn(cmd: list[str], env: dict[str, str], cwd: str) -> "Stream":
    s = aiohttp.ClientSession()
    try:
        ws = await s.ws_connect(f"{URL}/spawn", headers=auth(), max_msg_size=0)
        await ws.send_json({"cmd": cmd, "env": env, "cwd": cwd})
    except BaseException:
        await s.close()
        raise
    return Stream(s, ws)


class Stream:
    """Процесс из spawn, интерфейс как у incus.Stream."""

    def __init__(self, s: aiohttp.ClientSession, ws) -> None:
        self.s, self.ws, self.err = s, ws, ""

    async def write(self, data: bytes) -> None:
        await self.ws.send_bytes(data)

    async def chunks(self):
        try:
            async for m in self.ws:
                if m.type == WSMsgType.BINARY:
                    yield m.data
                elif m.type == WSMsgType.TEXT:
                    self.err = json.loads(m.data).get("err", "")
                    break
        finally:
            await self.ws.close()
            await self.s.close()

    async def close(self) -> None:
        await self.ws.send_str("close")

    async def kill(self) -> None:
        try:
            await self.ws.send_str("kill")
        except Exception:
            pass
        await self.ws.close()
        await self.s.close()


def allowed(req: web.Request) -> bool:
    return hmac.compare_digest(req.headers.get("Authorization", ""), auth()["Authorization"])


async def run_spawn(req: web.Request) -> web.WebSocketResponse:
    if not allowed(req):
        raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=0)
    await ws.prepare(req)
    d = json.loads((await ws.receive()).data)
    p = await asyncio.create_subprocess_exec(*d["cmd"], env=d["env"], cwd=d["cwd"], stdin=asyncio.subprocess.PIPE,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    err = b""

    async def pump() -> None:  # stdout клиенту, пока процесс его не закрыл
        while chunk := await p.stdout.read(65536):
            await ws.send_bytes(chunk)

    async def tail() -> None:
        nonlocal err
        while chunk := await p.stderr.read(65536):
            err = (err + chunk)[-2000:]

    async def feed() -> None:  # от клиента в stdin; кончается обрывом или «kill»
        async for m in ws:
            if m.type == WSMsgType.BINARY:
                p.stdin.write(m.data)
                await p.stdin.drain()
            elif m.data == "close":
                p.stdin.close()
            elif m.data == "kill":
                return

    out, inp = asyncio.gather(pump(), tail()), asyncio.ensure_future(feed())
    try:
        await asyncio.wait({out, inp}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if not out.done():
            p.kill()
        inp.cancel()
        await asyncio.gather(out, inp, return_exceptions=True)
        rc = await p.wait()
        if not ws.closed:
            await ws.send_str(json.dumps({"rc": rc, "err": err.decode(errors="replace")}))
            await ws.close()
    return ws


if __name__ == "__main__":
    # пустой токен пропустил бы «Bearer » — а за этим сервером docker.sock хоста
    assert len(os.environ.get("RESIDENT_TOKEN", "")) >= 32, "RESIDENT_TOKEN: openssl rand -hex 32"
    app = web.Application(client_max_size=2**26)
    app.router.add_get("/spawn", run_spawn)
    web.run_app(app, port=PORT, access_log=None)
