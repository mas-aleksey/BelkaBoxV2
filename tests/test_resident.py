"""Процесс ассистента рядом с оркестратором: python3 tests/test_resident.py."""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
import resident  # noqa: E402


async def main() -> None:
    p = await resident.spawn(["sh", "-c", 'echo "$X $PWD"; echo беда >&2; cat'], {"X": "1", "PATH": os.environ["PATH"]}, "/")
    out = p.chunks()
    assert await anext(out) == b"1 /\n"  # окружение — только переданное, без ключей коробки
    await p.write(b"hi\n")
    assert await anext(out) == b"hi\n"
    await p.close()
    assert [c async for c in out] == [] and await p.p.wait() == 0 and "беда" in p.err, p.err
    p = await resident.spawn(["sleep", "60"], {"PATH": os.environ["PATH"]}, "/")
    await p.kill()
    assert await p.p.wait() == -9
    await p.kill()  # уже мёртв — не ошибка
    print("ok")


asyncio.run(main())
