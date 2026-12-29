"""Разбор событий jsonl claude для ленты панели: команды, служебные пометки, вывод инструментов, diff правок."""

import re
from pathlib import Path

import render

# Потолок раскрытого аргумента шага. Медиана шага в песочнице — 244 символа, p90 —
# около 1700, но встречаются и тридцатитысячные: такой развернули бы лог на весь экран,
# а прочесть его всё равно негде. Обрезанную строку показываем без раскрытия.
FULL_ARG = 2000
# Сколько вывода инструмента показывать под шагом. Замер 2026-10-13 по живой сессии:
# медиана 219 символов и 4 строки, p90 — 2643 и 58, максимум 7676. Десять строк покрывают
# большинство целиком, а потолок в символах держит одну длинную строку (минифицированный
# JSON) от того, чтобы стать мегабайтом в потоке.
OUT_LINES = 10
OUT_CHARS = 1500
# Diff у Edit и Write: потолок строк на шаг и длины одной строки. Правка обычно в разы
# меньше, а Write большого файла иначе стал бы мегабайтом в потоке. Длина строки — от
# минифицированного кода, где весь файл одна строка.
DIFF_LINES = 120
# Шаги, у которых подписью служит путь файла.
FILE_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
DIFF_LINE_CHARS = 400


# Слеш-команда приезжает в транскрипт вот такой обёрткой, а не текстом человека.
COMMAND_RE = re.compile(
    r"<command-name>\s*(?P<name>[^<]+?)\s*</command-name>"
    r"(?:.*?<command-args>\s*(?P<args>[^<]*?)\s*</command-args>)?",
    re.S)

# Служебные обёртки, которые тоже приезжают user-сообщением, но человек их не писал.
# Список не выдуман: пересчитан по живым транскриптам — task-notification 20 штук,
# local-command-caveat 6, local-command-stdout 5. Неизвестный тег специально оставляем
# текстом человека: лучше показать лишнее, чем спрятать настоящее сообщение.
NOTES = {
    "task-notification": "фоновая задача завершилась",
    "local-command-caveat": "служебная пометка клиента",
    "local-command-stdout": "вывод локальной команды",
}
SERVICE_RE = re.compile(r"\A<([a-z-]{4,40})>")
SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.S)

# Служебные сообщения Claude Code (`isMeta`): он сам подкладывает их в разговор от имени
# пользователя. По всем транскриптам контейнера 2026-10-13 их три вида — тело скилла после
# `/скилл`, продолжение после обрыва и размеры прочитанной картинки. Узнаём по началу.
SKILL_META_RE = re.compile(r"\ABase directory for this skill: (\S+)")
IMAGE_META_RE = re.compile(r"\A\[Image: original (\d+)x(\d+)")
CONTINUE_META = "Continue from where you left off"
META_HEAD = 100


def _meta(text: str) -> dict:
    """Серая строка для служебного сообщения: что случилось, а не сколько символов.

    Незнакомый вид показываем головой текста — список видов растёт с версиями Claude
    Code, и новый не должен пропасть молча. По сотне символов его уже можно узнать и
    дописать сюда своё название.
    """
    if m := SKILL_META_RE.match(text):
        label = f"скилл {Path(m[1]).name}"
    elif m := IMAGE_META_RE.match(text):
        label = f"картинка {m[1]}×{m[2]}"
    elif text.startswith(CONTINUE_META):
        label = "продолжение после обрыва"
    else:
        label = render.clip(text, META_HEAD)
    return {"role": "note", "text": label}


def _diff(r) -> dict | None:
    """Diff правки для панели: куски с номерами строк, без файла целиком.

    `structuredPatch` — готовый unified diff от Claude Code: строки с префиксом `-`, `+`
    или пробелом, по три строки контекста, номера настоящие, из файла. У нового файла
    патча нет, есть `content` — он становится одним куском из сплошных `+`.

    `originalFile` рядом — весь файл до правки, и в поток он не идёт никогда: в нём нет
    ничего, чего не было бы в патче, а размер у него любой.
    """
    if not isinstance(r, dict):
        return None
    hunks = r.get("structuredPatch") or []
    new = r.get("type") == "create"
    if not hunks and new and isinstance(r.get("content"), str):
        lines = r["content"].split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        hunks = [{"oldStart": 0, "newStart": 1, "lines": ["+" + line for line in lines]}]
    total = sum(len(h.get("lines") or []) for h in hunks)
    shown, left = [], DIFF_LINES
    for h in hunks:
        if left <= 0:
            break
        lines = [render.strip_ansi(str(line))[:DIFF_LINE_CHARS]
                 for line in (h.get("lines") or [])[:left]]
        left -= len(lines)
        shown.append({"o": h.get("oldStart", 0), "n": h.get("newStart", 0), "lines": lines})
    if not total:
        return None
    return {"hunks": shown, "more": total - (DIFF_LINES - left), "new": new}


def _out(block: dict) -> dict | None:
    """Вывод инструмента для панели: первые строки, без картинок и без ANSI.

    Обрезаем здесь, а не в браузере: иначе мегабайтные выводы всё равно ехали бы по
    сети, чтобы там их выбросили. Картинка (`Read` по png) приходит base64 — в поток её
    не пускаем, оставляем слово. Пустой успешный вывод не шлём вовсе: шаг без OUT
    читается так же, а лишний кадр ничего не говорит. Пустая ошибка — шлём, красная
    полоса сама по себе сообщение.
    """
    raw = block.get("content")
    if isinstance(raw, list):
        raw = "\n".join(b.get("text", "") if b.get("type") == "text" else "[картинка]"
                        for b in raw if b.get("type") in ("text", "image"))
    text = render.strip_ansi(str(raw or "")).rstrip()
    err = bool(block.get("is_error"))
    if not text and not err:
        return None
    lines = text.split("\n")
    shown = "\n".join(lines[:OUT_LINES])[:OUT_CHARS]
    if shown != text:
        rest = len(lines) - (shown.count("\n") + 1)
        shown += f"\n… ещё {rest} строк" if rest > 0 else "…"
    return {"role": "out", "id": block.get("tool_use_id"), "text": shown, "err": err}


def _prompt(text: str) -> dict:
    """Строковое `user`-сообщение: промпт человека, слеш-команда или служебная врезка.

    Слеш-команду сжимаем до `/имя аргументы` — в сыром виде это три XML-подобных тега.
    Проверяем её первой: `local-command-caveat` часто идёт преамбулой к настоящей
    команде в том же сообщении, и команда тут главнее.

    Служебные врезки уходят в серую пометку. Иначе уведомление о фоновой задаче стоит
    в панели под подписью «ты», хотя человек не писал ни строки.
    """
    if m := COMMAND_RE.search(text):
        return {"role": "user", "text": f"{m['name']} {m['args'] or ''}".strip()}

    tag = SERVICE_RE.match(text)
    if not tag or not (label := NOTES.get(tag[1])):
        return {"role": "user", "text": text}

    if tag[1] == "task-notification" and (m := SUMMARY_RE.search(text)):
        label += ": " + " ".join(m[1].split())[:160]
    elif tag[1] == "local-command-stdout":
        body = " ".join(re.sub(r"</?local-command-stdout>", " ", text).split())
        if body:
            label += ": " + body[:160]
    return {"role": "note", "text": label}
