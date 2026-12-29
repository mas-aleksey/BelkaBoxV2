"""Markdown claude → HTML Telegram, кусками под лимит сообщения; подписи шагов инструментов."""

import html
import re
import textwrap

LIMIT = 4096
# Ширина, после которой <pre> на телефоне даёт горизонтальный скролл (он не переносит,
# а именно скроллит). Не влезли — сначала жмём широкие колонки с переносом внутри
# ячейки, и только если не помогло (колонок больше, чем места) — разворачиваем в список.
TABLE_WIDTH = 45
MIN_COL = 8  # уже — перенос рвёт слова в лапшу, лучше список

ICONS = {
    "Read": "📖",
    "Write": "✏️",
    "Edit": "✏️",
    "Bash": "🖥",
    "Glob": "🔍",
    "Grep": "🔍",
    "WebFetch": "🌐",
    "WebSearch": "🌐",
    "Task": "🤖",
    "TodoWrite": "📝",
}

ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()][AB012]")

# Теги, которые мы сами и ставим — только их и снимаем
# в plain(): всё остальное в тексте пришло от claude и тегом не является.
OPEN = re.compile(r"</?(?:b|i|u|s|code|pre)>|<a href=\"[^\"]*\">|</a>")


def strip_ansi(s: str) -> str:
    return ANSI.sub("", s)


def esc(s: str) -> str:
    """Экранировать текст, который кладём внутрь наших HTML-тегов.

    Вывод claude — не разметка: голый ``<`` из диффа или ``&`` из url иначе
    ломает parse_mode=HTML и Telegram отвергает всё сообщение."""
    return html.escape(str(s), quote=False)


# Markdown из вывода claude → HTML-теги Telegram. Порядок важен: сначала esc()
# всего текста, потом восстановление разметки — иначе `<` из диффа ломает parse_mode.
_FENCE = re.compile(r"```[^\n]*\n(.*?)(?:```|\Z)", re.S)
_INLINE = [
    (re.compile(r"(?<!`)`([^`\n]+)`(?!`)"), r"<code>\1</code>"),
    (re.compile(r"\*\*(\S(?:[^*]*\S)?)\*\*"), r"<b>\1</b>"),
    (re.compile(r"(?<![*\w])\*(\S(?:[^*\n]*\S)?)\*(?!\*)"), r"<i>\1</i>"),
    (re.compile(r"(?<![~\w])~~(\S(?:[^~]*\S)?)~~"), r"<s>\1</s>"),
    (re.compile(r"(?m)^(#{1,6})\s+(.+)$"), r"<b>\2</b>"),
    (re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)"), r'<a href="\2">\1</a>'),
]


# Таблицы Telegram не умеет вовсе: колонки сводит только моноширинный <pre>,
# а он не рендерит вложенные <b>/<code> — выделения в ячейках неизбежно теряются.
# Узкую таблицу отдаём колонками, широкую разворачиваем в список: скролл в <pre>
# читать хуже, чем длинный список.
_TABLE = re.compile(r"(?m)^[ \t]*\|.+\|[ \t]*\n[ \t]*\|[ \t:|-]+\|[ \t]*\n(?:[ \t]*\|.*\|[ \t]*(?:\n|\Z))+")
_MARKERS = re.compile(r"\*\*(.+?)\*\*|`(.+?)`|\*(.+?)\*")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _unmark(s: str) -> str:
    """Снять markdown-маркеры: внутри <pre> они всё равно не разметка, только шум."""
    return _MARKERS.sub(lambda m: m.group(1) or m.group(2) or m.group(3), s)


def table(block: str) -> str:
    """Markdown-таблица → <pre> с колонками или список — по ширине."""
    lines = [ln for ln in block.strip().split("\n") if ln.strip()]
    head, rows = _cells(lines[0]), [_cells(ln) for ln in lines[2:]]
    n = len(head)
    rows = [r[:n] + [""] * (n - len(r)) for r in rows]  # рваные строки не должны ронять рендер

    grid = [[_unmark(c) for c in r] for r in (head, *rows)]
    width = [max(len(r[i]) for r in grid) for i in range(n)]

    # Жмём самую широкую колонку, пока таблица не влезет: длинная ячейка переносится
    # внутри своей колонки, а не гонит всю таблицу в скролл.
    gaps = 2 * (n - 1)
    while sum(width) + gaps > TABLE_WIDTH and max(width) > MIN_COL:
        width[width.index(max(width))] -= 1

    if sum(width) + gaps <= TABLE_WIDTH:
        out = [grid[0], ["─" * w for w in width], *grid[1:]]
        body = "\n".join(_row(r, width) for r in out)
        return f"<pre>{esc(body)}</pre>"

    # Колонок больше, чем места: переносом уже не спасти — разворачиваем в список.
    # Тут разметка в ячейках живая, поэтому маркеры не срезаем.
    out = []
    for r in rows:
        first, *rest = (f"{head[i]}: {c}" for i, c in enumerate(r) if c)
        out.append("▪ " + _inline(esc(first)))
        out += ["  " + _inline(esc(x)) for x in rest]
        out.append("")
    return "\n".join(out).rstrip()


def _row(cells: list[str], width: list[int]) -> str:
    """Строка таблицы; ячейка шире своей колонки переносится, съезжая на строку вниз."""
    wrapped = [textwrap.wrap(c, width[i]) or [""] for i, c in enumerate(cells)]
    return "\n".join(
        "  ".join((w[ln] if ln < len(w) else "").ljust(width[i]) for i, w in enumerate(wrapped)).rstrip()
        for ln in range(max(len(w) for w in wrapped))
    )


def md(s: str) -> str:
    """Markdown claude → HTML Telegram. Всё неизвестное остаётся текстом."""
    out: list[str] = []
    pos = 0
    for m in _FENCE.finditer(s):
        out.append(_text(s[pos : m.start()]))
        out.append(f"<pre>{esc(m.group(1))}</pre>")
        pos = m.end()
    out.append(_text(s[pos:]))
    return "".join(out)


def _text(s: str) -> str:
    """Кусок вне код-блоков: таблицы — блоками, остальное — inline-разметкой."""
    out: list[str] = []
    pos = 0
    for m in _TABLE.finditer(s):
        out.append(_inline(esc(s[pos : m.start()])))
        out.append(table(m.group(0)))
        pos = m.end()
    out.append(_inline(esc(s[pos:])))
    return "".join(out)


def _inline(s: str) -> str:
    # code первым: разметку внутри `` `**x**` `` трогать нельзя, поэтому куски
    # <code> вырезаем и возвращаем на место после остальных замен.
    holes: list[str] = []

    def stash(m: re.Match) -> str:
        holes.append(f"<code>{m.group(1)}</code>")
        return f"\x00{len(holes) - 1}\x00"

    s = _INLINE[0][0].sub(stash, s)
    for pat, repl in _INLINE[1:]:
        s = pat.sub(repl, s)
    return re.sub(r"\x00(\d+)\x00", lambda m: holes[int(m.group(1))], s)


def first_arg(name: str, args: dict) -> str:
    """Чем подписан шаг в логе: самое говорящее поле вызова.

    `skill` идёт первым у своего инструмента: без него строка читалась как «Skill: Skill»
    — имя инструмента в роли аргумента, потому что ни одного знакомого ключа в вызове
    нет. Аргументы скилла дописываем следом, они и есть суть запуска.
    """
    if name == "Skill" and (skill := args.get("skill")):
        return f"{skill} {args.get('args') or ''}".strip()
    for key in ("file_path", "command", "pattern", "path", "url", "query", "prompt", "description"):
        if val := args.get(key):
            return str(val)
    return name


def clip(s: str, n: int) -> str:
    s = strip_ansi(str(s)).replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def fits(s: str, limit: int) -> bool:
    """Влезет ли plain-кусок в лимит после md(): теги и escape раздувают его втрое."""
    return len(md(s)) <= limit


def split(s: str, limit: int = LIMIT) -> list[str]:
    """Длинный текст → куски под лимит Telegram, по границам строк.
    Меряем md(кусок), а не сам кусок: режем plain (иначе рвём тег пополам),
    но в Telegram уходит HTML, который втрое длиннее.
    Строку, которая не влезает и в одиночку, режем пополам, пока не влезет.
    Таблицу режем по строкам с повтором шапки: без неё хвост — сырые пайпы."""
    out: list[str] = []
    for block in _blocks(s):
        for line in _fit(block, limit):
            if out and fits(out[-1] + "\n" + line, limit):
                out[-1] += "\n" + line
            else:
                out.append(line)
    return [c for c in out if c.strip()] or [s]


def _blocks(s: str) -> list[str]:
    """Текст → куски, где таблица идёт одним куском, остальное — построчно."""
    out: list[str] = []
    pos = 0
    for m in _TABLE.finditer(s):
        out += s[pos : m.start()].split("\n")
        out.append(m.group(0))
        pos = m.end()
    return out + s[pos:].split("\n")


def _fit(block: str, limit: int) -> list[str]:
    """Кусок → части, каждая из которых влезает в лимит."""
    if fits(block, limit):
        return [block]
    if _TABLE.fullmatch(block):
        head = block.split("\n")[:2]  # шапка + разделитель, повторяем в каждой части
        out, cur = [], list(head)
        for row in block.strip().split("\n")[2:]:
            if len(cur) > 2 and not fits("\n".join([*cur, row]), limit):
                out.append("\n".join(cur))
                cur = [*head, row]
            else:
                cur.append(row)
        return [*out, "\n".join(cur)]
    out = []
    while not fits(block, limit):
        cut = len(block) // 2
        while cut > 1 and not fits(block[:cut], limit):
            cut //= 2
        out.append(block[:cut])
        block = block[cut:]
    return [*out, block]


def plain(s: str) -> str:
    """HTML → читаемый текст. Фолбэк, когда Telegram отверг разметку."""
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = OPEN.sub("", s)
    return html.unescape(s)
