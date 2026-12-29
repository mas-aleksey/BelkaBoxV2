"""Клиент Incus против его REST API: заготовка воркспейса из setup.sh, постоянный контейнер, команда, уборка за собой."""

import asyncio

import box
from box import BOXES, IMAGE, MADE, write

import incus


async def bases(i):
    root = box.TMP / "rootfs/base-w/root"
    await i.base("w", None, None)
    assert not BOXES
    one = b"cd /root; echo x >>made; mkdir -p log; date +%N >log/at"
    assert await i.base("w", one, "br") is None and list(BOXES) == ["base-w"] and (root / "made").read_text() == "x\n"
    assert MADE[0]["source"] == {"type": "image", "alias": "agent-base"} and MADE[0]["devices"]["eth0"]["network"] == "br"
    assert await i.base("w", one, "br") is None and len(MADE) == 1  # тот же скрипт — не пересобирать
    # Упал на любой строке — ошибка скрипта, прежняя заготовка цела, стройка убрана.
    for bad, text in ("echo нет пакета >&2; false; echo дальше >made", "нет пакета"), ("nosuchprogram", "nosuchprogram"), ("exit 4", "код 1"):
        assert text in await i.base("w", bad.encode(), None) and list(BOXES) == ["base-w"] and (root / "made").read_text() == "x\n", bad
    # Новый образ коробки — пересобрать; прогон берёт копию заготовки, а без неё — образ.
    IMAGE["id"] = "v2"
    n = len(MADE)
    assert await i.base("w", one, None) is None and len(MADE) == n + 1 and MADE[-1]["source"]["type"] == "image"
    a = await i.create("a", 512, {}, image="base-w")
    assert MADE[-1]["source"] == {"type": "copy", "source": "base-w"} and MADE[-1]["config"] == {"limits.memory": "512MiB"}
    assert (await i.exec(a, ["cat", "/root/made"], {}, 9, "/"))[1] == "x\n"
    await i.base("w", None, None)
    assert list(BOXES) == [a]  # setup.sh удалили — снова чистый образ
    await i.kill(a)
    b = await i.create("b", 512, {}, image="base-w")
    assert MADE[-1]["source"] == {"type": "image", "alias": "agent-base"}
    await i.kill(b)
    assert not BOXES


async def keeping(i):
    notes = {"/personal": ("personal", True)}
    n = len(MADE)
    assert await i.keep("a", 512, {}) == await i.keep("a", 512, {}) == "keep-a" and len(MADE) == n + 1
    # Конфиг поменялся: пока в контейнере работают — тот же, затихло — новый.
    await i.keep("a", 512, {}, notes, busy=True)
    assert len(MADE) == n + 1
    await i.keep("a", 512, {}, notes)
    assert len(MADE) == n + 2 and MADE[-1]["devices"]["disk0"]["path"] == "/personal" and list(BOXES) == ["keep-a"]
    BOXES["keep-a"]["status"] = "Stopped"  # хост перезагружался
    await i.keep("a", 512, {}, notes)
    assert len(MADE) == n + 3 and BOXES["keep-a"]["status"] == "Running"
    assert await i.memory("keep-a") == (0, 8 * 2**30)


async def commands(i):
    run = lambda *cmd, **kw: i.exec("keep-a", ["sh", "-c", *cmd], kw.pop("env", {}), kw.pop("timeout", 9), "/", **kw)
    big = "я" * 200_000
    assert await run("cat; echo $A >&2; exit 3", env={"A": "b"}, stdin=big) == (3, big, "b\n")
    assert await run("cat") == (0, "", "")  # без запроса stdin закрыт: иначе claude ждал бы его вечно
    try:
        await run("sleep 9", timeout=1)
        raise AssertionError("срок не сработал")
    except TimeoutError:
        pass


async def tidy(i):
    # Контейнер создан, но не стартовал — за собой убирает.
    was = set(BOXES)
    try:
        await i.create("c", 512, {}, {"/state": ("нет такой папки", False)})
        raise AssertionError("создался")
    except RuntimeError as e:
        assert "Missing source path" in str(e), e
    assert set(BOXES) == was, BOXES
    try:
        await i.memory("нет")
        raise AssertionError("нет такого")
    except RuntimeError as e:
        assert "Instance not found" in str(e), e


async def test():
    await box.network()
    i = incus.Incus()
    for part in (bases, keeping, commands, tidy):
        await part(i)

box.run(test)
