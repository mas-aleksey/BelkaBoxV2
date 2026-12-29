"""Claude ассистента с доступом к серверу: процесс рядом с оркестратором, а не в LXC (agents.RESIDENT)."""

import asyncio
from asyncio.subprocess import PIPE


async def spawn(cmd: list[str], env: dict[str, str], cwd: str) -> "Stream":
    return Stream(await asyncio.create_subprocess_exec(*cmd, env=env, cwd=cwd, stdin=PIPE, stdout=PIPE, stderr=PIPE))


class Stream:
    """Процесс из spawn, интерфейс как у incus.Stream."""

    def __init__(self, p: asyncio.subprocess.Process) -> None:
        self.p, self.err = p, ""
        self._drain = asyncio.ensure_future(self._stderr())

    async def _stderr(self) -> None:
        while chunk := await self.p.stderr.read(65536):
            self.err = (self.err + chunk.decode(errors="replace"))[-2000:]

    async def write(self, data: bytes) -> None:
        self.p.stdin.write(data)
        await self.p.stdin.drain()

    async def chunks(self):
        while chunk := await self.p.stdout.read(65536):
            yield chunk

    async def close(self) -> None:
        self.p.stdin.close()

    async def kill(self) -> None:
        if self.p.returncode is None:
            self.p.kill()
