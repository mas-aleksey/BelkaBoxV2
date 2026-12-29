"""Контейнеры агентов через REST API Incus: одноразовый LXC прогона и постоянный — чат-агента.

Сертификат ограничен проектом инстанса: только непривилегированные контейнеры, диски —
только из `workspaces/` и `personal/` под HOST_DATA_ROOT (`restricted.devices.disk.paths`
проекта), сеть — только мост агентов.
"""

import asyncio
import hashlib
import json
import os
import secrets
import ssl
from pathlib import Path, PurePosixPath

import aiohttp
from aiohttp import WSMsgType

URL = os.environ.get("INCUS_URL", "")
CERTS = Path(os.environ.get("INCUS_CERTS", "/data/incus"))
PROJECT = os.environ.get("INCUS_PROJECT", "")
NETWORK = os.environ.get("INCUS_NETWORK", "")
# Incus монтирует по путям хоста, не оркестратора.
HOST_ROOT = Path(os.environ.get("HOST_DATA_ROOT", ""))
SWAP = asyncio.Lock()  # замена заготовки и копия с неё — по очереди


def _ssl() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(CERTS / "server.crt"))
    ctx.check_hostname = False  # сертификат сервера самоподписан, проверяется сам ключ
    ctx.load_cert_chain(CERTS / "client.crt", CERTS / "client.key")
    return ctx


class Incus:
    def __init__(self) -> None:
        self.s = aiohttp.ClientSession(URL, connector=aiohttp.TCPConnector(ssl=_ssl()))

    async def close(self) -> None:
        await self.s.close()

    async def _req(self, method: str, path: str, **kw) -> dict:
        kw.setdefault("params", {})["project"] = PROJECT
        async with self.s.request(method, path, **kw) as r:
            d = await r.json()
        if d.get("type") == "error":
            raise RuntimeError(f"incus {method} {path}: {d.get('error')}")
        return d

    async def _wait(self, d: dict, timeout: float | None = None) -> dict:
        """Дождаться операции; None — без лимита со стороны Incus."""
        # лимит запроса чуть больше срока Incus, иначе общий в 300 с у aiohttp рвёт долгий exec
        kw = {"params": {"timeout": str(int(timeout))}, "timeout": aiohttp.ClientTimeout(total=timeout + 30)} if timeout else {}
        try:
            md = (await self._req("GET", f"{d['operation']}/wait", **kw))["metadata"]
        except RuntimeError as e:  # так Incus отвечает на истёкший timeout у wait
            if "deadline exceeded" in str(e):
                raise TimeoutError from e
            raise
        if md["status"] == "Running":
            raise TimeoutError
        if md["status"] != "Success":
            raise RuntimeError(f"incus: {md.get('err') or md['status']}")
        return md

    async def names(self) -> list[str]:
        return [u.rsplit("/", 1)[1].split("?")[0] for u in (await self._req("GET", "/1.0/instances"))["metadata"]]

    async def memory(self, name: str) -> tuple[int, int]:
        """Занято и лимит памяти контейнера, байты."""
        m = (await self._req("GET", f"/1.0/instances/{name}/state"))["metadata"]["memory"]
        return m["usage"], m["total"]

    async def kill(self, name: str) -> None:
        """Ephemeral-контейнер удаляется сам, когда остановлен; постоянный — DELETE следом."""
        try:
            await self._wait(await self._req("PUT", f"/1.0/instances/{name}/state",
                                             json={"action": "stop", "force": True}), 30)
        except Exception:
            pass
        try:  # остановленный, но ещё не ephemeral-удалённый
            await self._wait(await self._req("DELETE", f"/1.0/instances/{name}"), 30)
        except Exception:
            pass

    async def keep(self, agent: str, memory_mb: int, files: dict[str, bytes],
                   disks: dict[str, tuple[str, bool]] = {}, network: str | None = None,
                   image: str = "agent-base", name: str = "", busy: bool = False) -> str:
        """Постоянный контейнер: чат-агента для его живых процессов (live.py) или браузера (browser.py). Создание и загрузка
        LXC — около 8 с, а ответа ждёт человек. Жив и собран с теми же памятью, дисками и образом —
        тот же; иначе пересоздаётся. После рестарта хоста он остановлен — тоже пересоздаётся.
        busy — в нём работают: живой не трогать, новый конфиг возьмёт первый запуск в тишине."""
        # Новая заготовка контейнер не меняет: в нём могут идти разговоры. Сменится с рестартом коробки.
        img = image if image.startswith("base-") else await self._print(image)
        sig = hashlib.sha256(json.dumps([memory_mb, disks, files, img, network], sort_keys=True, default=str).encode()).hexdigest()[:16]
        name = name or f"keep-{agent}"
        try:
            md = (await self._req("GET", f"/1.0/instances/{name}?recursion=1"))["metadata"]
            if md["status"] == "Running" and (busy or md["config"].get("user.sig") == sig):
                return name
            await self.kill(name)
        except RuntimeError:  # нет такого
            pass
        return await self.create(agent, memory_mb, files, disks, name=name, sig=sig, network=network, image=image)

    async def _print(self, image: str) -> str:
        return (await self._req("GET", f"/1.0/images/aliases/{image}"))["metadata"]["target"]

    async def base(self, ws: str, script: bytes | None, network: str | None) -> str | None:
        """Заготовка воркспейса base-<ws>: остановленный контейнер из agent-base, где отработал его setup.sh.
        Собрана тем же скриптом — ничего не делает, скрипта нет — удаляет. Скрипт упал — его ошибка,
        прежняя заготовка остаётся."""
        name, tmp, old = f"base-{ws}", f"build-{ws}", None
        if name in await self.names():
            old = (await self._req("GET", f"/1.0/instances/{name}"))["metadata"]["config"].get("user.sig")
        if script is None:
            if old:
                await self.kill(name)
            return None
        sig = hashlib.sha256(script + (await self._print("agent-base")).encode()).hexdigest()[:16]
        if sig == old:
            return None
        await self.kill(tmp)
        await self.create(ws, 2048, {"/root/setup.sh": script}, name=tmp, sig=sig, network=network)
        try:
            # код 127 Incus выдаёт за сбой самого exec и теряет stderr — отсюда exit 1
            rc, _, err = await self.exec(tmp, ["sh", "-c", "bash -euo pipefail /root/setup.sh || exit 1"],
                                         {"DEBIAN_FRONTEND": "noninteractive"}, 1800, "/root")
            if rc:
                return err.strip()[-1000:] or f"код {rc}"
            await self._wait(await self._req("PUT", f"/1.0/instances/{tmp}/state", json={"action": "stop", "timeout": 60}), 90)
            async with SWAP:
                await self.kill(name)
                await self._wait(await self._req("POST", f"/1.0/instances/{tmp}", json={"name": name}))
            return None
        except TimeoutError:
            return "не уложился в 30 минут"
        finally:  # после замены его уже нет
            await self.kill(tmp)

    async def create(self, agent: str, memory_mb: int, files: dict[str, bytes],
                     disks: dict[str, tuple[str, bool]] = {}, name: str = "", sig: str = "",
                     network: str | None = None, image: str = "agent-base") -> str:
        """files — в rootfs; disks — путь в контейнере → (каталог от HOST_DATA_ROOT, только чтение).
        network — мост воркспейса из workspace.yaml, нет — общий NETWORK. image — образ Incus или base-<ws>,
        заготовка воркспейса: её нет — agent-base.
        name и sig — постоянный контейнер из keep(), иначе одноразовый run-…"""
        name = name or f"run-{agent}-{secrets.token_hex(3)}"[:63]
        async with SWAP:
            source = {"type": "image", "alias": image}
            if image.startswith("base-"):
                source = {"type": "copy", "source": image} if image in await self.names() else {**source, "alias": "agent-base"}
            await self._wait(await self._req("POST", "/1.0/instances", json={
                "name": name, "ephemeral": not sig, "type": "container", "source": source,
                "config": {"limits.memory": f"{memory_mb}MiB", **({"user.sig": sig} if sig else {})},
                "devices": {
                    **{f"disk{i}": {"type": "disk", "source": str(HOST_ROOT / src), "path": path,
                                    "readonly": str(ro).lower()}
                       for i, (path, (src, ro)) in enumerate(disks.items())},
                    "eth0": {"type": "nic", "network": network or NETWORK, "name": "eth0"},
                },
            }))
        try:
            await self._wait(await self._req("PUT", f"/1.0/instances/{name}/state",
                                             json={"action": "start"}), 60)
            # Старт не ждёт DHCP: без адреса первые запросы агента падают на DNS.
            for _ in range(60):
                st = (await self._req("GET", f"/1.0/instances/{name}/state"))["metadata"]
                eth = (st.get("network") or {}).get("eth0") or {}
                if any(a["family"] == "inet" for a in eth.get("addresses", [])):
                    break
                await asyncio.sleep(0.5)
            else:
                raise RuntimeError(f"{name}: нет адреса на eth0 за 30 с")
            # После старта: шаблоны образа при старте перезаписывают /etc/hosts.
            # Каталоги — по порядку от корня: API создаёт только последний, на существующий не ругается.
            for d in sorted({str(p) for f in files for p in PurePosixPath(f).parents} - {"/"}):
                await self._req("POST", f"/1.0/instances/{name}/files", params={"path": d}, data=b"",
                                headers={"X-Incus-type": "directory", "X-Incus-mode": "0755"})
            for path, data in files.items():
                await self._put(name, path, data)
        except BaseException:
            await self.kill(name)
            raise
        return name

    async def _put(self, name: str, path: str, data: bytes) -> None:
        await self._req("POST", f"/1.0/instances/{name}/files", params={"path": path},
                        data=data, headers={"X-Incus-type": "file", "X-Incus-mode": "0644"})

    async def exec(self, name: str, cmd: list[str], env: dict[str, str],
                   timeout: float, cwd: str = "/agent", stdin: str = "") -> tuple[int, str, str]:
        """Команда в контейнере. Таймаут — TimeoutError, контейнер гасит вызывающий."""
        # stdin задан всегда: у exec без websocket он открыт, и `claude -p` ждёт его вечно.
        src = "/root/stdin" if stdin else "/dev/null"
        if stdin:
            await self._put(name, src, stdin.encode())
        op = await self._req("POST", f"/1.0/instances/{name}/exec", json={
            "command": ["sh", "-c", f'exec "$@" <{src}', "sh", *cmd], "environment": env, "cwd": cwd,
            "wait-for-websocket": False, "interactive": False, "record-output": True,
        })
        md = await self._wait(op, timeout)
        out = []
        for fd in ("1", "2"):
            async with self.s.get(md["metadata"]["output"][fd], params={"project": PROJECT}) as r:
                out.append((await r.read()).decode(errors="replace"))
        return md["metadata"]["return"], out[0], out[1]

    async def spawn(self, name: str, cmd: list[str], env: dict[str, str], cwd: str = "/agent") -> "Stream":
        """Живой процесс: stdin, stdout и stderr — websocket'ы exec. Закрытый stdin — EOF процессу."""
        op = (await self._req("POST", f"/1.0/instances/{name}/exec", json={
            "command": cmd, "environment": env, "cwd": cwd, "wait-for-websocket": True, "interactive": False,
        }))["metadata"]
        ws = {fd: await self.s.ws_connect(f"/1.0/operations/{op['id']}/websocket",
                                          params={"secret": secret, "project": PROJECT})
              for fd, secret in op["metadata"]["fds"].items()}
        return Stream(ws)


class Stream:
    """Процесс из Incus.spawn. Тот же интерфейс у resident.Stream: write, chunks, close, kill, err."""

    def __init__(self, ws: dict) -> None:
        self.ws, self.err = ws, ""
        self._drain = asyncio.ensure_future(self._stderr())

    async def _stderr(self) -> None:
        async for m in self.ws["2"]:
            if m.type == WSMsgType.BINARY:
                self.err = (self.err + m.data.decode(errors="replace"))[-2000:]

    async def write(self, data: bytes) -> None:
        await self.ws["0"].send_bytes(data)

    async def chunks(self):
        """stdout кусками; конец — когда процесс закрыл его (Incus шлёт пустой текст и закрывает)."""
        async for m in self.ws["1"]:
            if m.type != WSMsgType.BINARY:
                break
            yield m.data

    async def close(self) -> None:
        await self.ws["0"].close()

    async def kill(self) -> None:
        try:
            await self.ws["control"].send_json({"command": "signal", "signal": 9})
        except Exception:
            pass
        for w in self.ws.values():
            await w.close()
