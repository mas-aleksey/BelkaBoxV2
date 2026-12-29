"""Браузер агента: свой LXC browser-<агент> в сети его воркспейса — есть у кого permissions.browser.

Контейнер появляется, когда агент пришёл по CDP (gateway.py) или человек открыл окно (web.py), и
удаляется через permissions.browser.idle_min минут без подключений. Профиль — на диске workspaces/<ws>/browser/<агент>, агентам
он не виден. `shared: true` — вместо своего браузер главного агента воркспейса: его входы и домены.
Портов наружу у контейнера нет: до CDP и VNC — socat через exec Incus. Образ — browser/build.sh.
"""

import asyncio
import logging
import os
import re
import tempfile
import time
from collections import Counter
from contextlib import asynccontextmanager

import aiohttp

log = logging.getLogger("browser")
CDP, VNC = 2001, 5901
UID = 2001  # пользователь browser в образе
MEMORY_MB = 2048
LANG = os.environ.get("BROWSER_LANG", "en-US")
IDLE_MIN = 5  # минут без подключений до сна, если у агента нет своего idle_min
STARTED = time.monotonic()
INC = None  # клиент Incus: на его сессии держатся все подключения
LOCKS: dict[str, asyncio.Lock] = {}
OPEN: Counter = Counter()  # контейнер → подключений сейчас
USED: dict[str, float] = {}  # контейнер → когда было последнее
TTL: dict[str, float] = {}  # контейнер → с до сна; после рестарта оркестратора — IDLE_MIN до первого подключения


def rules(allowed: list) -> str:
    """allowed_domains → --host-resolver-rules: остальные имена и адреса не резолвятся; `*` — без правил."""
    for d in allowed:
        if not re.fullmatch(r"[\w.*-]+", str(d), re.ASCII):  # запятая дописала бы своё правило
            raise ValueError(f"permissions.browser.allowed_domains: {d!r} — не шаблон домена")
    return "" if "*" in allowed else " , ".join(["MAP * ~NOTFOUND", *(f"EXCLUDE {d}" for d in allowed)])


async def ensure(agent: str) -> str:
    """Имя контейнера с работающим браузером: спит — поднять, около 4 с."""
    global INC
    import agents
    from incus import Incus

    INC = INC or Incus()
    a = agents.load(agent)
    if a["permissions"]["browser"].get("shared"):
        agent = a["workspace"]  # имя главного
        a = agents.load(agent)
    cfg = a["permissions"]["browser"]
    env = f'RULES="{rules(cfg.get("allowed_domains") or [])}"\nTZ={agents.TZ}\nBROWSER_LANG={LANG}\n'
    profile = agents.WS / a["workspace"] / "browser" / agent
    box = f"browser-{agent}"
    TTL[box] = 60 * float(cfg.get("idle_min", IDLE_MIN))
    async with LOCKS.setdefault(box, asyncio.Lock()):
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        os.chown(profile, agents.ROOT_UID + UID, agents.ROOT_UID + UID)
        await INC.keep(agent, MEMORY_MB, {"/etc/browser.env": env.encode()},
                       {"/profile": (f"workspaces/{a['workspace']}/browser/{agent}", False)},
                       a["network"], "agent-browser", name=box)
        rc, _, err = await INC.exec(box, ["systemctl", "start", "chromium"], {}, 40, "/")
        if rc:
            raise RuntimeError(f"{box}: {err.strip()}")
        USED[box] = time.monotonic()
    return box


@asynccontextmanager
async def connect(agent: str, port: int):
    """Поток до порта в контейнере браузера; пока открыт — браузер не засыпает."""
    box, p = await ensure(agent), None
    OPEN[box] += 1
    try:
        p = await INC.spawn(box, ["socat", "-", f"TCP:127.0.0.1:{port},nodelay"], {}, "/")
        yield p
    finally:
        OPEN[box] -= 1
        USED[box] = time.monotonic()
        if p:
            await p.kill()


async def relay(p, chunks, send) -> None:
    """Байты в обе стороны, пока не закрылась любая."""
    async def up():
        async for data in chunks:
            await p.write(data)

    async def down():
        async for data in p.chunks():
            await send(data)

    tasks = [asyncio.ensure_future(up()), asyncio.ensure_future(down())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@asynccontextmanager
async def cdp(agent: str):
    """HTTP-клиент до CDP браузера агента: aiohttp ходит в unix-сокет, за ним — connect()."""
    async def accept(r, w):
        async def chunks():
            while data := await r.read(65536):
                yield data

        async def send(data):
            w.write(data)
            await w.drain()

        try:
            async with connect(agent, CDP) as p:
                await relay(p, chunks(), send)
        except Exception:
            log.exception("%s: CDP", agent)
        finally:
            w.close()

    with tempfile.TemporaryDirectory() as d:
        async with await asyncio.start_unix_server(accept, f"{d}/cdp"), aiohttp.ClientSession(
                "http://localhost", connector=aiohttp.UnixConnector(f"{d}/cdp")) as s:
            yield s


async def sleep_idle() -> None:
    """Усыпить браузеры без подключений. Список — из Incus: после рестарта оркестратора они живы."""
    from incus import Incus

    global INC
    INC = INC or Incus()
    for box in await INC.names():
        if not box.startswith("browser-"):
            continue
        async with LOCKS.setdefault(box, asyncio.Lock()):
            if OPEN[box] or time.monotonic() - USED.get(box, STARTED) < TTL.get(box, 60 * IDLE_MIN):
                continue
            try:  # Chromium дописывает профиль; остановленный рестартом хоста — сразу удалить
                await INC.exec(box, ["systemctl", "stop", "chromium"], {}, 20, "/")
            except Exception as e:
                log.warning("%s: %s", box, e)
            await INC.kill(box)
            log.info("%s: сон", box)


async def sweeper() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await sleep_idle()
        except Exception:
            log.exception("уборка браузеров")
