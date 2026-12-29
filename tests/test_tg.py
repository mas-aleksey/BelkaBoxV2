"""Сообщение из Telegram → текст агенту и ответ агента → Telegram, без сети: бот, база и whisper — фейки.

Запуск: python3 tests/test_tg.py.
"""

import asyncio
import io
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

os.environ["TG_ALLOWED_USER_ID"], os.environ["TG_CHAT_ID"] = "42", "-100"
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from aiogram.exceptions import TelegramBadRequest  # noqa: E402

import actions  # noqa: E402
import agents  # noqa: E402
import tg  # noqa: E402
import threads  # noqa: E402

agents.WS = Path(tempfile.mkdtemp())
SENT, SAID, IDS, PLAIN = [], [], [], []
tg.ALBUM_WAIT = 0.05


def later(value=None):
    return asyncio.sleep(0, value)


class Bot:
    async def get_file(self, file_id):
        if file_id == "big":
            raise TelegramBadRequest(None, "Bad Request: file is too big")
        return NS(file_path=f"photos/{file_id}.jpg")

    async def download_file(self, path, dest=None):
        if dest is None:
            return io.BytesIO(b"ogg")
        Path(dest).write_bytes(path.encode())

    async def send_message(self, text, parse_mode=None, **kw):
        if parse_mode and PLAIN:
            raise TelegramBadRequest(None, "can't parse entities")
        SENT.append((text, parse_mode))
        return NS(message_id=len(SENT))


def msg(i, **kw):
    return NS(**{**dict.fromkeys(("text", "caption", "quote", "photo", "document", "video", "audio", "voice", "media_group_id",
                                  "reply_to_message")),
                 "message_id": i, "message_thread_id": 7, "from_user": NS(id=42), "chat": NS(id=42),
                 "react": lambda r: later(), "reply": lambda t: later(SAID.append(t)), **kw})


tg.bot = Bot()
tg.assistant = lambda: "a"
tg.mine = lambda chat: ["a"]
agents.load = lambda name: {"workspace": "w"}
threads.latest = threads.find = lambda *a: later({"id": 5, "agent": "a", "session": "s", "msg_ids": []})
threads.add_msgs = lambda tid, ids: later(IDS.extend(ids))
actions.answer = lambda t, mid, text: later("одобрено" if text == "да" else None)
ROUTED = []
tg.route = lambda agent, text, tid, m: later(ROUTED.append(text))


async def main():
    up = agents.WS / "w/workspace/files/uploads"
    for handler in (tg.dm, tg.reply):  # личка и тема группы — одинаково
        await handler(msg(1, text="привет", quote=NS(text="цит")))
        assert ROUTED.pop() == "Цитата из сообщения: «цит»\n\nпривет"
        await handler(msg(2, text="да"))
        assert SAID.pop() == "одобрено" and not ROUTED

        await handler(msg(3, caption="чек", document=NS(file_id="f", file_name="a.pdf")))
        head, path = ROUTED.pop().split("\n\n")
        assert head == "чек" and path.startswith("/workspace/files/uploads/") and path.endswith("-3-a.pdf"), path
        assert (up / path.rpartition("/")[2]).read_bytes() == b"photos/f.jpg"

        # Альбом — одно сообщение агенту, порядок как в чате; у фото имени нет — берётся у Telegram.
        del IDS[:]
        await asyncio.gather(*(handler(msg(i, media_group_id="g", photo=[NS(file_id="s"), NS(file_id=f"p{i}")],
                                           caption="альбом" if i == 10 else None)) for i in (11, 10)))
        head, paths = ROUTED.pop().split("\n\n")
        assert head == "альбом" and [p[-10:] for p in paths.split("\n")] == ["10-p10.jpg", "11-p11.jpg"], paths
        assert sorted(IDS) == [10, 11] and not ROUTED and not tg.ALBUMS

        await handler(msg(4, document=NS(file_id="big", file_name="x")))
        assert "20 МБ" in SAID.pop() and not ROUTED

        tg.hear = lambda voice: later("купи хлеб")
        await handler(msg(5, voice=NS(file_id="v")))
        assert ROUTED.pop() == "[голосовое] купи хлеб"

        async def broken(voice):
            raise OSError("whisper")
        tg.hear = broken
        await handler(msg(6, voice=NS(file_id="v")))
        assert "голосовое" in SAID.pop() and not ROUTED

    # Реплай на сообщение фонового агента в личке — ему, а не ассистенту.
    real, tg.route = tg.route, lambda agent, text, tid, m: later(ROUTED.append(agent))
    threads.latest = lambda *a: later({"id": 6, "agent": "bg", "session": "s", "msg_ids": [1]})
    await tg.dm(msg(7, text="x"))
    assert ROUTED.pop() == "bg"
    tg.route = real

    # Чужой в группе — молча мимо.
    await tg.reply(msg(8, text="x", from_user=NS(id=1)))
    assert not ROUTED and not SAID

    # Ответ — с разметкой; отвергнутая разметка — тем же текстом без неё; длинное — частями до 4096.
    assert await tg.post("a", 42, "**да** <b") == [1] and SENT.pop() == ("<b>да</b> &lt;b", "HTML")
    PLAIN.append(1)
    await tg.post("a", 42, "**да** <b")
    assert SENT.pop() == ("да <b", None)
    PLAIN.clear()
    await tg.post("a", 42, "```\n" + "x < y\n" * 2000 + "```")
    assert len(SENT) > 2 and all(len(t) <= 4096 for t, _ in SENT), [len(t) for t, _ in SENT]
    assert await tg.post("a", 42, "") == []


asyncio.run(main())
print("tg ok")
