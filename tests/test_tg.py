"""Сообщение из Telegram → текст агенту и ответ агента → Telegram: личка с главным и тема фонового агента."""

import asyncio

import box
from aiohttp import web
from box import CALLS, FILES, GROUP, OWNER, REFUSE, said, tell, until

import agents
import gateway

ASKED, SESSION, ANSWER, VOICE = [], [], ["ответ"], ["купи хлеб"]
box.write("home/workspace.yaml", "admin: true\nmain: {model: opus}\n")
box.agent("home", "bot")
box.write("shop/workspace.yaml", "telegram: {chat_id: -100600}\nmain: {}\n")
box.agent("shop", "seller")


WAIT = asyncio.Event()  # снят — модель думает
WAIT.set()


async def model(r):
    ASKED.append(r["text"].partition("\n\nПоследней строкой")[0])  # без хвоста про JSON-итог, он только у прогонов
    SESSION.append(r["session"])
    await WAIT.wait()
    return ANSWER[0]


async def whisper(r):
    form = await r.post()
    assert r.headers["Authorization"] == "Bearer w" and form["file"].file.read() == b"ogg"
    return web.json_response({"text": VOICE[0]}) if VOICE[0] else web.Response(status=500)


async def asked(n=1):
    """Что дошло до модели после последнего вызова."""
    await until(lambda: len(ASKED) >= n)
    out = ASKED[:]
    ASKED.clear()
    return out if n > 1 else out[0]


async def message(**to):
    """Одно и то же в личке и в теме: цитата, файлы, альбом, голосовое."""
    chat = to.get("chat", OWNER)
    noise = lambda: [m for m in said(chat) if "20 МБ" in m["text"] or "голосовое" in m["text"]]
    tell("привет", quote={"text": "цит", "position": 0}, **to)
    assert await asked() == "Цитата из сообщения: «цит»\n\nпривет"

    n = tell(None, caption="чек", document={"file_id": "f1", "file_unique_id": "u", "file_name": "a.pdf"}, **to)
    head, path = (await asked()).split("\n\n")
    assert head == "чек" and path.startswith("/workspace/files/uploads/") and path.endswith(f"-{n}-a.pdf"), path
    assert (box.WS / f"home{path}").read_bytes() == b"pdf"

    # Альбом — одно сообщение агенту, порядок как в чате; у фото имени нет — берётся у Telegram.
    photo = lambda i: [{"file_id": f, "file_unique_id": "u", "width": 1, "height": 1} for f in ("small", f"p{i}.jpg")]
    a, b = (tell(None, media_group_id="g", photo=photo(i), caption=c, **to) for i, c in ((1, "альбом"), (2, None)))
    head, paths = (await asked()).split("\n\n")
    assert head == "альбом" and [p.split("-", 2)[2] for p in paths.split("\n")] == [f"{a}-p1.jpg", f"{b}-p2.jpg"], paths

    voice = {"file_id": "v", "file_unique_id": "u", "duration": 1}
    VOICE[0] = "купи хлеб"
    tell(None, voice=voice, **to)
    assert await asked() == "[голосовое] купи хлеб"

    # Не скачалось, не расшифровалось — человеку, а не агенту.
    was = len(noise())
    VOICE[0] = ""
    tell(None, voice=voice, **to)
    tell(None, document={"file_id": "big", "file_unique_id": "u", "file_name": "x"}, **to)
    await until(lambda: len(noise()) == was + 2)
    assert not ASKED


async def files(thread):
    """Файл от агента: главный — в личку, фоновый — в свою тему; чужое, наружу и слишком большое — отказ."""
    main, bot = gateway.issue("home", {}), gateway.issue("bot", {})
    sent = lambda: [c for c in CALLS if c["method"] == "sendDocument"]
    state = agents.load("bot")["state"]
    state.mkdir(parents=True, exist_ok=True)
    box.write("home/workspace/files/отчёт.txt", "итог")
    box.write("home/workspace/secret.txt", "главному")
    (state / "a.csv").write_text("1")
    for token, path, to in ((main, "/workspace/files/отчёт.txt", {"chat_id": str(OWNER)}), (bot, "/state/a.csv", {"chat_id": str(GROUP), "message_thread_id": str(thread)}),
                            (bot, "/workspace/files/отчёт.txt", {"chat_id": str(GROUP), "message_thread_id": str(thread)})):
        err, text = await box.tool(token, "send_file", path=path, caption="вот")
        assert not err, text
        c = sent()[-1]
        assert to.items() <= c.items() and c["caption"] == "вот", c
        name, data = c[c["document"].removeprefix("attach://")]
        assert name == path.rsplit("/", 1)[1] and data == ("1" if "csv" in name else "итог").encode(), (name, data)
    box.write("shop/workspace/x.txt", "чужое")
    (box.WS / "home/workspace/files/link").symlink_to(box.WS / "shop/workspace/x.txt")
    with open(box.WS / "home/workspace/files/big", "wb") as f:
        f.truncate(50_000_001)
    for token, path in ((main, "/workspace/files/link"), (main, "/workspace/../../shop/workspace/x.txt"), (main, "/workspace/нет"), (main, "/workspace/files"),
                        (main, "/workspace/files/big"), (main, "/etc/passwd"), (bot, "/workspace/secret.txt"), (bot, "/workspace/files/../secret.txt")):
        err, text = await box.tool(token, "send_file", path=path)
        assert err and ("нет файла" in text or "50 МБ" in text), (path, text)
    assert len(sent()) == 3


async def test():
    box.model = model
    box.routes.append(web.post("/whisper/v1/audio/transcriptions", whisper))
    FILES.update({"f1": b"pdf", "p1.jpg": b"1", "p2.jpg": b"2", "v": b"ogg"})
    REFUSE["getFile"] = lambda d: "file is too big" if d["file_id"] == "big" else None
    await box.start()

    await message()  # личка
    assert not [c for c in CALLS if c["method"] == "createForumTopic"]

    # Первый прогон заводит тему агента и пишет в неё; ответ в теме продолжает разговор, а не заводит новый.
    tell("/run bot", GROUP)
    assert await asked() == "Инструкция"
    out = await until(lambda: [m for m in said(GROUP) if m["text"] == "ответ"])
    thread = int(out[0]["message_thread_id"])
    del SESSION[:-1]
    await message(chat=GROUP, thread=thread)
    assert len(set(SESSION)) == 1, SESSION
    await files(thread)

    # /new в личке — новый разговор; реплай на старое сообщение — в тот, где оно было.
    tell("первый")
    await asked()
    await until(lambda: said(OWNER)[-1]["text"] == "ответ")
    old = said(OWNER)[-1]["id"]
    tell("/new")
    await until(lambda: said(OWNER)[-1]["text"].startswith("Новая сессия"))
    for text, reply in (("в новой", None), ("в старой", old), ("снова в старой", None)):
        tell(text, reply=reply)
        assert await asked() == text
    first, new, back, same = SESSION[-4:]
    assert first == back == same != new, SESSION[-4:]

    # Очередь: первому сообщению ждать некого, второму — одного.
    tell("/new")
    await until(lambda: said(OWNER)[-1]["text"].startswith("Новая сессия"))
    WAIT.clear()
    queue = lambda: [m["text"] for m in said(OWNER) if "в очереди" in m["text"]]
    tell("долгое")
    assert await asked() == "долгое" and not queue(), queue()
    tell("следом")
    await until(queue)
    WAIT.set()
    assert await asked() == "следом" and queue() == ["⏳ в очереди, впереди 1"], queue()

    # Чужой — молча мимо; группа чужого воркспейса агента не видит; команды без агента.
    was = len(said())
    for to in ({"chat": GROUP, "thread": thread}, {"chat": 7}):
        tell("впусти", uid=7, **to)
    tell("/run bot", uid=7, chat=GROUP)
    tell("/run bot", chat=-100600)
    assert (await until(lambda: said(-100600)))[0]["text"] == "Агенты: seller, shop"
    assert len(said()) == was + 1, said()[was:]
    tell("после чужих", GROUP, thread)  # тем же путём и позже: пропусти бот чужого, модель увидела бы его первым
    assert await asked() == "после чужих"
    await box.idle()
    assert not ASKED, ASKED

    # Ответ — с разметкой; отвергнутая разметка — тем же текстом без неё; длинное — частями до 4096.
    async def answer(text, n=1):
        was, ANSWER[0] = len(said(GROUP)), text
        tell("ещё", GROUP, thread)
        await asked()
        return [(m["text"], m.get("parse_mode")) for m in (await until(lambda: len(said(GROUP)) >= was + n and said(GROUP)))[was:]]
    assert await answer("**да** <b") == [("<b>да</b> &lt;b", "HTML")]
    long = await answer("```\n" + "x < y\n" * 2000 + "```", 4)
    assert all(len(t) <= 4096 for t, _ in long) and "".join(t for t, _ in long).count("x &lt; y") == 2000, [len(t) for t, _ in long]
    REFUSE["sendMessage"] = lambda d: "can't parse entities" if d.get("parse_mode") else None
    assert await answer("**да** <b") == [("да <b", None)]

box.run(test)
