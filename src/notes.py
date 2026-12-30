"""personal/ — клон репозитория заметок: в коробке `/personal`, на хосте `${HOST_DATA_ROOT}/personal`.

Чтение — диски LXC только на чтение, по папкам `permissions.notes.read`: `[purchases/*, careers/*]`,
`["*"]` — весь клон. Остальных папок в контейнере нет вовсе. Запись — только `notes.write` здесь,
по шаблонам `permissions.notes.write`: pull --rebase, файл, commit, push. Не вышло — клон
возвращается к origin, агенту ошибка; force push нет.
"""

import asyncio
import datetime
import logging
import os
import posixpath
import re
from pathlib import Path

import gateway

log = logging.getLogger("notes")
ROOT = Path(os.environ.get("PERSONAL_DIR", "/personal"))
LOCK = asyncio.Lock()  # ponytail: один клон — git по очереди


async def git(*args: str) -> str:
    p = await asyncio.create_subprocess_exec("git", "-C", str(ROOT), *args, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.STDOUT)
    out = (await p.communicate())[0].decode(errors="replace")
    if p.returncode:
        raise RuntimeError(f"git {args[0]}: {out.strip()[-500:]}")
    return out


def bad(path: str) -> bool:
    return path.startswith(("/", "..")) or ".git" in path.split("/")


def read_dirs(perms: dict) -> list[str]:
    """Папки клона для дисков LXC, '' — весь клон."""
    out = []
    for p in (perms.get("notes") or {}).get("read") or []:
        d = posixpath.normpath(str(p).removesuffix("*").rstrip("/") or ".")
        d = "" if d == "." else d
        if bad(d) or any(c in d for c in "*?[") or not (ROOT / d).is_dir():
            raise ValueError(f"notes.read: {p!r} — папка personal/ с /* на конце или '*'")
        out.append(d)
    return out


async def pull() -> None:
    """Перед прогоном с notes.read: клон мог отстать от чужих пушей."""
    async with LOCK:
        try:
            await git("pull", "--rebase", "-q")
        except RuntimeError as e:  # прогон идёт на старом клоне
            log.warning("%s", e)


async def puller() -> None:
    """Живые процессы разговоров держат клон открытым часами: чужие пуши — раз в пять минут."""
    while (ROOT / ".git").exists():
        await pull()
        await asyncio.sleep(300)


@gateway.tool("notes", "Записать файл в personal/ целиком: путь от корня клона, полный текст, что изменено. "
              "Сразу коммит и пуш. Ошибка конфликта — перечитай файл и запиши снова.",
              {"path": {"type": "string"}, "content": {"type": "string"}, "message": {"type": "string"}})
async def notes_write(ctx: dict, args: dict) -> dict:
    path = posixpath.normpath(str(args.get("path", "")))
    if bad(path) or path == ".":
        raise gateway.Denied(f"PermissionDenied: путь {path!r} вне personal/")
    gateway.require(ctx, "notes", "write", path)
    text = str(args.get("content", ""))
    if text.startswith("---"):
        text = re.sub(r"(?m)^updated: .*$", f"updated: {datetime.date.today()}", text, count=1)
    f = ROOT / path
    async with LOCK:
        await git("pull", "--rebase", "-q")
        try:
            r = f.resolve()  # симлинк из клона наружу или в .git (хуки)
            if not r.is_relative_to(ROOT.resolve()) or r.is_relative_to((ROOT / ".git").resolve()):
                raise gateway.Denied(f"PermissionDenied: {path!r} ведёт за пределы personal/")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
            await git("add", "--", path)
            if not (await git("status", "--porcelain", "--", path)).strip():
                return {"path": path, "commit": None}
            await git("-c", f"user.name=belkaboxv2 {ctx['agent']}", "-c", "user.email=belkaboxv2@localhost",
                      "commit", "-q", "-m", str(args.get("message") or f"{ctx['agent']}: {path}"))
            try:
                await git("push", "-q")
            except RuntimeError:  # кто-то запушил между pull и push
                await git("pull", "--rebase", "-q")
                await git("push", "-q")
        except BaseException:
            for a in (("rebase", "--abort"), ("reset", "-q", "--hard", "@{u}"), ("clean", "-fdq")):
                try:
                    await git(*a)
                except RuntimeError:
                    pass
            raise
        sha = (await git("rev-parse", "--short", "HEAD")).strip()
    gateway.audit.info("%s: notes.write %s %s", ctx["agent"], path, sha)
    return {"path": path, "commit": sha}
