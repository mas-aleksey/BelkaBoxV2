"""Заготовка воркспейса из setup.sh без Incus: когда собирается, что остаётся после ошибки.

Запуск: python3 tests/test_incus.py. Запросы к Incus — фейки.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
os.environ["WORKSPACES_DIR"] = tempfile.mkdtemp()

import agents  # noqa: E402
import flows  # noqa: E402
import incus  # noqa: E402


class Fake(incus.Incus):
    def __init__(self):
        self.box, self.built, self.posts = {}, 0, []  # box: контейнер → подпись

    async def _req(self, method, path, **kw):
        if method == "GET" and path == "/1.0/instances":
            return {"metadata": [f"{path}/{n}" for n in self.box]}
        if method == "GET" and "/aliases/" in path:
            return {"metadata": {"target": "f1"}}
        name = path.split("/")[3]
        if method == "GET":
            return {"metadata": {"config": {"user.sig": self.box[name]}}}
        if method == "POST":
            self.box[kw["json"]["name"]] = self.box.pop(name)
        return {}

    async def _wait(self, d, timeout=None):
        return d

    async def kill(self, name):
        self.box.pop(name, None)

    async def create(self, agent, memory_mb, files, disks={}, name="", sig="", network=None, image="agent-base"):
        assert image == "agent-base"  # каждая сборка — с чистой базы
        self.box[name], self.script, self.built = sig, files["/root/setup.sh"], self.built + 1

    async def exec(self, name, cmd, env, timeout, cwd="/agent"):
        return (1, "", "нет такой программы\n") if self.script == b"bad" else (0, "", "")


async def main():
    i = Fake()
    assert await i.base("w", None, None) is None and not i.box
    assert await i.base("w", b"one", None) is None and list(i.box) == ["base-w"]
    one = i.box["base-w"]
    await i.base("w", b"one", None)
    assert i.built == 1  # тот же файл — не пересобирать
    assert await i.base("w", b"bad", None) == "нет такой программы" and i.box == {"base-w": one}  # прежняя цела
    await i.base("w", b"two", None)
    assert list(i.box) == ["base-w"] and i.box["base-w"] != one
    await i.base("w", None, None)
    assert not i.box  # файл удалили — снова чистая база

    # Слежение: упавший скрипт — одно сообщение в чат, до правки файла не повторяется.
    f = agents.WS / "w/workspace/setup.sh"
    f.parent.mkdir(parents=True)
    (agents.WS / "w/workspace.yaml").write_text("main: {}\n")
    f.write_text("bad")
    ticks = []

    async def post(ws, topic, text):
        i.posts.append((ws, text))

    async def topic(ws):
        return 1

    async def tick(_):
        ticks.append(i.built)
        if len(ticks) == 2:
            f.write_text("good")
            os.utime(f, (1, 1))
        if len(ticks) == 3:
            raise asyncio.CancelledError

    incus.Incus, flows.tg.post, flows.topic, flows.asyncio.sleep = lambda: i, post, topic, tick
    i.built = 0
    try:
        await flows.bases()
    except asyncio.CancelledError:
        pass
    assert ticks == [1, 1, 2], ticks
    assert [w for w, _ in i.posts] == ["w"] and "нет такой программы" in i.posts[0][1], i.posts
    assert list(i.box) == ["base-w"]


class Api(incus.Incus):
    """keep и exec целиком; запросы к Incus записываются."""

    def __init__(self):
        self.sig, self.killed, self.sent = "", [], []

    async def _req(self, method, path, **kw):
        self.sent.append((path.rsplit("/", 1)[1], kw))
        return {"metadata": {"status": "Running", "config": {"user.sig": self.sig}, "return": 0, "output": {}}}

    async def _wait(self, d, timeout=None):
        raise TimeoutError  # дальше запуска тесту не нужно

    async def kill(self, name):
        self.killed.append(name)

    async def create(self, *a, name, sig, **kw):
        self.sig = sig
        return name


async def boxes():
    i, notes = Api(), {"/personal": ("personal", True)}
    await i.keep("a", 1, {}, image="base-w")
    i.killed.clear()
    # Конфиг поменялся: пока в контейнере работают — тот же, затихло — новый.
    assert await i.keep("a", 1, {}, notes, image="base-w", busy=True) == "keep-a" and not i.killed
    await i.keep("a", 1, {}, notes, image="base-w")
    assert i.killed == ["keep-a"]

    # Запрос любой длины — файлом на stdin, не в argv; без него stdin закрыт.
    async def run(**kw):
        i.sent.clear()
        try:
            await i.exec("a", ["claude"], {}, 1, **kw)
        except TimeoutError:
            return i.sent
    big = "я" * 200_000
    (_, put), (_, ex) = await run(stdin=big)
    assert put["data"] == big.encode() and ex["json"]["command"][2].endswith("<" + put["params"]["path"])
    ((_, ex),) = await run()
    assert ex["json"]["command"][2].endswith("</dev/null")


asyncio.run(main())
asyncio.run(boxes())
print("ok")
