"""Воркспейсы и агенты — `${HOST_DATA_ROOT}/workspaces/<ws>/`:

    workspace.yaml           # права воркспейса и настройки главного, см. workspace(); правят человек
                             # и ассистент. Лежит рядом с workspace/: агентам не видно
    keys.env                 # ключи почты и сервисов: ими пользуется коробка, агентам не видно, см. keys()
    workspace/               # главный агент — сам воркспейс: это его /workspace и cwd, на запись целиком.
                             # Права — ACL для хостового uid 1000 и root контейнера (1000000)
      .env                   # переменные главного; у фонового — только свои, staff/agents/<имя>/.env
      setup.sh               # что поставить поверх agent-base всем агентам воркспейса, см. flows.bases()
      CLAUDE.md              # инструкции всем: главному — как проектный, остальным — --append-system-prompt
      files/                 # файлы проектов: у фоновых агентов — /workspace/files, только на чтение
      repos/                 # общий рабочий каталог команды: /workspace/repos, фоновым — по полю repos
      secrets/<тема>/.env    # пароли главного, фоновым не видны
      staff/                 # служебное
        claude/              # CLAUDE_CONFIG_DIR главного: сессии; CLAUDE.md — его инструкции
        agents/<имя>/        # фоновый: agent.yaml, PROMPT.md, preflight.py, .env; в LXC — /agent, только чтение
        states/<имя>/        # его состояние и сессии claude: в LXC — /state

Имя агента уникально на всю коробку: по нему ключуются таблицы, workflow DBOS, профили
браузера и контейнеры. Имя главного — id воркспейса. Курсор preflight пишет в `/state/<файл>.next`: в силу он вступает
после удачного прогона (settle).

Код агента выполняется только в его LXC, в оркестраторе — никогда. Прогон — одноразовый LXC;
разговор человека с главным агентом — живой процесс claude, см. live.py.
`agent.yaml`:
    title: Почта             # имя в панели; нет — имя агента
    trigger: {cron: "0 10 * * *"}   # или/и mail: [gmail] — прогон на новое письмо в INBOX
    model: haiku             # самая новая haiku, claude-haiku-4-5 — закрепить; нет поля — defaults воркспейса, потом haiku
    limits: {max_turns: 30, timeout_sec: 900, memory_mb: 512}
    permissions: {}          # инструменты Gateway, см. gateway.py; notes — notes.py;
                             # browser: {allowed_domains: ["*.dhl.com"]} — свой браузер, {shared: true} — браузер главного, browser.py
    repos: ro                # /workspace/repos: ro — чтение, rw — запись; нет поля — репозиториев нет
    retention_days: 14       # разговор без движения дольше — ночью удаляется вместе с журналом
    parallel: 2              # до двух прогонов сразу, в одном разговоре — по одному; preflight отдаёт
                             # JSON {ключ: текст}: новость по ключу идёт в разговор этого ключа, "" — в новый
"""

import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import yaml

import gateway
import notes

WS = Path(os.environ.get("WORKSPACES_DIR", "/workspaces"))
log = logging.getLogger("agents")
ROOT_UID = 1000000  # непривилегированный root контейнера на хосте, база idmap Incus
POOL = os.environ.get("POOL_RELAY", "")  # адрес ретранслятора для LXC, когда шлюз из ANTHROPIC_BASE_URL оттуда не виден
API = "https://api.anthropic.com"
MODEL_VARS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
POOL_HOST = urlsplit(POOL).hostname
TZ = os.environ.get("TZ", "UTC")
GATEWAY = os.environ.get("INCUS_GATEWAY", "")
MCP_URL = f"http://{GATEWAY}:{gateway.PORT}/mcp"
# claude есть в образе самой коробки — главный admin-воркспейса работает рядом с оркестратором, а не в LXC, и видит
# то, что compose смонтировал оркестратору, например docker.sock. В образе шаблона claude нет.
RESIDENT = bool(shutil.which("claude"))
RESIDENT_MCP = f"http://localhost:{gateway.PORT}/mcp"
LIMITS = {"max_turns": 30, "timeout_sec": 900, "memory_mb": 512}
DAILY = "0 8 * * *"  # разбор дня главного по умолчанию, daily.py; cron: "" — выключен
RETENTION, CLAUDE_KEEP = 14, 60  # дней: по умолчанию; своя чистка claude — позже любой нашей
# Скиллы коробки, главным: claude находит их по --add-dir /opt/box. У resident они в его образе.
SKILLS, BOX = Path("/opt/box/.claude/skills"), "/opt/box"  # в образе коробки; в контейнере агента
# Файлы в /repos от человека для контейнера — чужие (nobody): без этого git откажется с ними работать.
GIT_SAFE = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")  # имя агента — в именах контейнеров и расписаний
LATIN = str.maketrans(dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",  # ъ и ь — пусто
                               "a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch  y  e yu ya".split(" "))))
NEWS = "Новое по проверке preflight:"
# Последней строкой ответа агент отдаёт итог; инструкция дописывается к любому PROMPT.md.
ASK = "\n\nПоследней строкой ответа выведи JSON одной строкой: "  # отсюда панель прячет хвост, и в старых сессиях
RESULT = (ASK + '{"status": "ok" | '
          '"need_human" | "error", "title": "предмет и итог, до 40 знаков", "message": "текст для пользователя, пустая строка — писать нечего", "summary": '
          '"что проверено и сделано", "tags": ["метка"]}. need_human — только если без ответа '
          'человека работу не закончить; сделал и предлагаешь продолжить — ok. title — имя разговора в списке: '
          'номер тикета, MR или отправитель первым, потом чем кончилось. tags — '
          'необязательные короткие метки итога для статистики, если промпт их задаёт. Если промпт задаёт ключ '
          'задачи разговора, добавь "key": новости preflight по этому ключу придут в этот разговор — и "task": название '
          'задачи, 2-4 слова. title тогда — что с задачей сейчас, без номера: чего ждёт или чем кончилась; "due" — срок ГГГГ-ММ-ДД, если он есть; status — '
          '"waiting", если своё сделал и дальше ждёт других (ревью, ответ, доставка), ok — задача закончена.')


def root(ws: str) -> Path:
    """Рабочая папка воркспейса — /workspace его главного агента."""
    return WS / ws / "workspace"


def upload(ws: str, name: str) -> tuple[Path, str]:
    """Куда класть вложение человека и путь к нему, как его видит агент: у всех агентов он один."""
    f = inside(ws, root(ws) / "files" / "uploads" / f"{time.strftime('%Y%m%d-%H%M%S')}-{Path(name).name}")
    f.parent.mkdir(parents=True, exist_ok=True)
    return f, f"/workspace/files/uploads/{f.name}"


def staff(ws: str) -> Path:
    return root(ws) / "staff"


MAX_TEXT = 100_000  # CLAUDE.md уходит в argv claude: одна строка ядра — до 128 КиБ


def inside(ws: str, p: Path) -> Path:
    """Путь из рабочей папки: её пишет главный агент, симлинк наружу дал бы оркестратору прочесть,
    переписать или смонтировать чужое. ponytail: проверка до чтения, подмена в промежутке — не закрыта."""
    if not p.resolve().is_relative_to(root(ws).resolve()):
        raise ValueError(f"{p.relative_to(WS)}: ссылка за пределы воркспейса {ws}")
    return p


def text(ws: str, p: Path) -> str:
    if (n := inside(ws, p).stat().st_size) > MAX_TEXT:
        raise ValueError(f"{p.relative_to(WS)}: {n} байт, больше {MAX_TEXT}")
    return p.read_text()


def admin(ws: str) -> bool:
    try:
        return workspace(ws)["admin"]
    except Exception:  # кривой workspace.yaml — не admin
        return False


def index() -> dict[str, str]:
    """Агент → воркспейс. Имя одно на коробку: за ним расписание, браузерный профиль, тема. Дубль —
    имя за копией admin-воркспейса, иначе выключены обе: главный не заберёт чужое имя. Главный —
    сам воркспейс, его имя — id воркспейса; фоновому это имя не взять."""
    found, wss = {}, workspaces()
    for ws in wss:
        try:
            if workspace(ws)["main"] is not None and NAME.fullmatch(ws):
                found[ws] = [ws]
        except Exception:  # кривой workspace.yaml: главного нет, фоновые работают
            pass
    for f in sorted(WS.glob("*/workspace/staff/agents/*/agent.yaml")):
        if f.parent.name in wss:
            log.error("агент %s: имя занято воркспейсом", f.parent)
        elif NAME.fullmatch(f.parent.name):
            found.setdefault(f.parent.name, []).append(f.parents[4].name)
        else:
            log.error("агент %s: имя — латиница, цифры, дефис, до 31 знака", f.parent)
    out = {}
    for n, wss in found.items():
        if len(wss) > 1:
            log.error("агент %s есть в воркспейсах %s", n, ", ".join(wss))
            if len(wss := [w for w in wss if admin(w)]) != 1:
                continue
        out[n] = wss[0]
    return out


def names() -> list[str]:
    return sorted(index())


@lru_cache
def from_yaml(s: str) -> dict:
    """YAML настроек, один раз на текст: панель читает их каждую секунду. Словарь общий — не менять."""
    return yaml.safe_load(s) or {}


def workspaces() -> list[str]:
    return sorted(p.parent.name for p in WS.glob("*/workspace.yaml"))


def create(title: str, icon: str) -> str:
    """Новый воркспейс: папка с доступом человеку (1000) и root-у контейнеров, workspace.yaml с главным.
    Имя папки — название латиницей, занятое — с номером. Почту, заметки, группу и сеть человек дописывает сам."""
    name = re.sub(r"[^a-z0-9]+", "-", title.lower().translate(LATIN))[:28].strip("-") or "ws"
    ws, n, taken = name, 1, names()
    while ws in taken or (WS / ws).exists():
        n += 1
        ws = f"{name}-{n}"
    root(ws).mkdir(parents=True)
    subprocess.run(["setfacl", "-m", f"u:1000:rwx,u:{ROOT_UID}:rwx,g::rwx,d:u:1000:rwx,d:u:{ROOT_UID}:rwx,d:g:1000:rwx",
                    root(ws)], check=True)
    f = WS / ws / "workspace.yaml"
    f.write_text(yaml.safe_dump({"title": title, **({"icon": icon} if icon else {}), "main": {
        "model": "sonnet", "permissions": {"agents": {"can_ask": ["*"]}}}}, allow_unicode=True, sort_keys=False))
    for p in (WS / ws, root(ws), f):
        os.chown(p, 1000, 1000)
    return ws


def keys(ws: str) -> dict[str, str]:
    """Ключи воркспейса, keys.env: `MAIL_<ЯЩИК>_USER` и `_PASS` — см. adapters/mail.py, `<СЕРВИС>_<АГЕНТ>_KEY` —
    gateway.key(). Ящики отсюда — потолок trigger.mail, permissions.mail.accounts и calendar агентов."""
    return dotenv(WS / ws / "keys.env")


def workspace(ws: str) -> dict:
    """`workspace.yaml` — что агентам воркспейса можно; ключи модели — в .env оркестратора:

        title: Личное
        icon: 🏠                      # эмодзи или 1–3 буквы на кнопке в панели; нет — первая буква title
        main: {model: sonnet, permissions: {agents: {can_ask: ["*"]}}}
                                      # главный агент — поля agent.yaml; нет ключа — главного нет.
                                      # Чат воркспейса, живые процессы в keep-<ws>, limits.memory_mb — на процесс.
                                      # разбор дня в 8:00 — сам записывает важное, см. daily.py; trigger: {cron: ""} — выключить
        admin: true                   # только у ассистента: его главному — личка бота. Есть claude в образе
                                      # коробки — он resident: работает рядом с оркестратором, без границ, см. RESIDENT
        access: work                  # доступ к модели ACCESS_WORK_* из .env коробки, см. access();
                                      # нет — доступ коробки ANTHROPIC_* и CLAUDE_CODE_OAUTH_TOKEN
        notes: {read: ["*"], write: ["*"]}  # потолок permissions.notes агентов; нет — personal/ закрыт
        telegram: {chat_id: -100…}    # своя группа с темами; нет — общая TG_CHAT_ID
        defaults: {model: sonnet, effort: low, limits: {max_turns: 30}}  # под agent.yaml
        network: incusbr-p1           # свой мост Incus с VPN-шлюзом; нет — общий INCUS_NETWORK
    """
    cfg = from_yaml((WS / ws / "workspace.yaml").read_text())
    notes_ = cfg.get("notes") or {}
    title = str(cfg.get("title") or ws)
    w = {"id": ws, "title": title, "icon": str(cfg.get("icon") or title[0].upper()), "access": cfg.get("access"),
         "mail": sorted(k[5:-5].lower() for k, v in keys(ws).items() if v and re.fullmatch("MAIL_.+_USER", k)),
         "notes": {k: notes_.get(k) or [] for k in ("read", "write")},
         "chat": (cfg.get("telegram") or {}).get("chat_id"), "defaults": cfg.get("defaults") or {},
         "main": (cfg["main"] or {}) if "main" in cfg else None, "admin": cfg.get("admin", False), "dir": root(ws),
         "network": cfg.get("network")}
    if not (isinstance(notes_, dict) and isinstance(w["defaults"], dict)
            and all(isinstance(v, list) for v in w["notes"].values()) and isinstance(w["chat"], int | None)
            and isinstance(w["main"], dict | None) and isinstance(w["admin"], bool) and isinstance(w["network"], str | None)
            and (w["access"] is None or isinstance(w["access"], str) and NAME.fullmatch(w["access"]))):
        raise ValueError(f"{ws}/workspace.yaml: notes — {{read, write}} списков, defaults — "
                         "словарь, telegram.chat_id — число, main — поля agent.yaml, admin — true или false, network — имя моста, "
                         "access — имя из строчных латинских букв, цифр и -")
    if w["network"]:  # свой мост — граница воркспейса: второй воркспейс на нём видел бы агентов и VPN первого
        shared = [o for o in workspaces() if o != ws and _network(o) == w["network"]]
        if shared:
            raise ValueError(f"{ws}/workspace.yaml: мост {w['network']} уже у {', '.join(shared)}")
    return w


def _network(ws: str):
    try:
        return from_yaml((WS / ws / "workspace.yaml").read_text()).get("network")
    except Exception:  # кривой чужой workspace.yaml — его ошибка, не этого
        return None


def within(vals: list, pats: list) -> bool:
    """Агент не шире воркспейса: каждое значение равно шаблону воркспейса или лежит под его
    префиксом `pre*`. Шаблоны сложнее `pre*` — только буквально: вложенность глобов не проверить,
    а `..` normpath превратил бы `purchases/../*` в весь клон."""
    def under(v: str, p: str) -> bool:
        return v == p or (p.endswith("*") and not any(c in p[:-1] for c in "*?[") and v.startswith(p[:-1]))
    return all(".." not in str(v).split("/") and any(under(str(v), str(p)) for p in pats) for v in vals)


def load(name: str) -> dict:
    ws = index()[name]
    w, main = workspace(ws), name == ws
    if main:  # главный — сам воркспейс: настройки в workspace.yaml, инструкции — staff/claude/CLAUDE.md
        cfg, home, prompt, src = dict(w["main"]), root(ws), "", f"{ws}/workspace.yaml main"
        state = inside(ws, staff(ws) / "claude")  # /workspace у главного на запись: staff/claude он может подменить ссылкой
    else:
        home, src = inside(ws, staff(ws) / "agents" / name), f"{name}/agent.yaml"
        cfg = from_yaml(text(ws, home / "agent.yaml"))
        state, prompt = inside(ws, staff(ws) / "states" / name), text(ws, home / "PROMPT.md")
    if not isinstance(cfg, dict):
        raise ValueError(f"{src}: словарь полей")
    if main and "mail" in (cfg.get("trigger") or {}):  # промпта у главного нет, по расписанию — разбор дня, daily.py
        raise ValueError(f"{src}: trigger.mail у главного нет, письма — у фоновых агентов")
    for k in ("access", "main", "admin", "resident", "network"):
        if k in cfg:
            raise ValueError(f"{src}: {k} — в workspace.yaml воркспейса {ws}")
    d = w["defaults"]
    cfg = {**{k: d[k] for k in ("model", "effort") if k in d}, **cfg}
    limits = {**LIMITS, **(d.get("limits") or {}), **(cfg.get("limits") or {})}
    for k, v in limits.items():
        if not isinstance(v, int) or v <= 0:
            raise ValueError(f"{src}: limits.{k} — целое больше нуля")
    perms = cfg.get("permissions") or {}
    if not isinstance(perms, dict) or not all(isinstance(v, dict) for v in perms.values()):
        raise ValueError(f"{src}: permissions — словарь разделов")
    if (perms.get("browser") or {}).get("shared") and "browser" not in ((w["main"] or {}).get("permissions") or {}):
        raise ValueError(f"{src}: browser.shared — а у главного агента {ws} браузера нет, его включает человек в workspace.yaml")
    try:
        dirs = notes.read_dirs(perms)
    except ValueError as e:
        raise ValueError(f"{src}: {e}") from None
    repos = cfg.get("repos")
    dm = main and w["admin"]
    resident = dm and RESIDENT
    if repos not in (None, "rw", "ro"):
        raise ValueError(f"{src}: repos — rw или ro")
    if "workspace" in perms:
        raise ValueError(f"{src}: инструменты workspace выдаёт main в workspace.yaml, не permissions")
    parallel = cfg.get("parallel")
    if parallel is not None and (main or not isinstance(parallel, int) or parallel < 1):
        raise ValueError(f"{src}: parallel — целое больше нуля, у фонового агента")
    keep = cfg.get("retention_days", RETENTION)
    if not isinstance(keep, int) or not 0 < keep < CLAUDE_KEEP:
        raise ValueError(f"{src}: retention_days — целое от 1 до {CLAUDE_KEEP - 1}")
    mail = (cfg.get("trigger") or {}).get("mail") or []
    if not resident:
        notes_ = perms.get("notes") or {}
        for what, vals, pats in (("trigger.mail", mail, w["mail"]),
                                 ("permissions.mail.accounts", (perms.get("mail") or {}).get("accounts"), w["mail"]),
                                 ("permissions.calendar.accounts", (perms.get("calendar") or {}).get("accounts"), w["mail"]),
                                 ("permissions.calendar.write", (perms.get("calendar") or {}).get("write"), w["mail"]),
                                 ("permissions.notes.read", notes_.get("read"), w["notes"]["read"]),
                                 ("permissions.notes.write", notes_.get("write"), w["notes"]["write"])):
            if not within(vals or [], pats):
                raise ValueError(f"{src}: {what} {vals} шире воркспейса {ws}: {pats}")
    return {"title": str(cfg.get("title") or name), "model": cfg.get("model", "haiku"), "effort": cfg.get("effort"), "retention_days": keep,
            "parallel": parallel, "access": w["access"], "network": w["network"], "cron": (cfg.get("trigger") or {}).get("cron", DAILY if main else None) or None,
            "mail": mail, "dm": dm, "resident": resident, "workspace": ws, "main": main, "repos": repos,
            "limits": limits, "permissions": perms, "notes": dirs,
            "dir": home, "state": state, "prompt": prompt}


def configs() -> dict[str, dict]:
    """Все агенты для циклов коробки: кривой agent.yaml или workspace.yaml — в лог, остальные работают."""
    out = {}
    for n in names():
        try:
            out[n] = load(n)
        except Exception as e:  # ValueError, YAMLError, нет workspace.yaml или PROMPT.md
            log.error("агент %s не загружен: %s", n, e)
    return out


def claude_dir(name: str) -> Path:
    """CLAUDE_CONFIG_DIR агента на диске коробки: сессии. Агента уже нет в индексе — ищется по
    воркспейсам: ночная чистка забывает его сессии."""
    ws = index().get(name)
    if ws == name:
        return inside(ws, staff(ws) / "claude")
    if ws:
        return staff(ws) / "states" / name / ".claude"
    return next(WS.glob(f"*/workspace/staff/states/{name}/.claude"), staff(name) / "claude")


def access(name: str | None) -> dict:
    """Доступ к модели: `access: <имя>` воркспейса — ACCESS_<ИМЯ>_URL, _KEY, _TOKEN из .env коробки;
    нет имени — стандартные ANTHROPIC_BASE_URL, ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN коробки.
    TOKEN — подписка Claude (claude setup-token); KEY с URL — пул или шлюз; один KEY — ключ Anthropic.
    Что за адресом, коробка не знает: подписки по ключу выбирает пул."""
    p = f"ACCESS_{name.upper().replace('-', '_')}_" if name else None
    names = (p + "URL", p + "KEY", p + "TOKEN") if p else ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
    url, key, token = (os.environ.get(v) for v in names)
    if bool(key) == bool(token):
        raise ValueError(f"доступ к модели: в .env нужен ровно один из {names[1]} и {names[2]}")
    if token:
        return {"kind": "subscription", "token": token, "url": API}
    return {"kind": "key", "key": key, "url": (url or API).rstrip("/"), "host": urlsplit(url).hostname if url else None}


def model_env(acc: dict, relay: bool) -> dict:
    """Переменные claude для доступа. relay — агент в LXC: шлюз — через ретранслятор POOL_RELAY."""
    if acc["kind"] == "subscription":
        return {"CLAUDE_CODE_OAUTH_TOKEN": acc["token"]}
    env = {"ANTHROPIC_API_KEY": acc["key"]}
    if acc["host"]:
        env["ANTHROPIC_BASE_URL"] = POOL if relay and acc["host"] == POOL_HOST else acc["url"]
    return env


def headers(acc: dict) -> dict:
    """Заголовки запроса оркестратора к модели по доступу."""
    if acc["kind"] == "subscription":
        return {"authorization": f"Bearer {acc['token']}", "anthropic-beta": "oauth-2025-04-20", "anthropic-version": "2023-06-01"}
    return {"x-api-key": acc["key"], "anthropic-version": "2023-06-01"}


ALIASES = ("fable", "opus", "sonnet", "haiku")
CATALOG: list[dict] = []
REREAD = 0.0  # когда перечитать каталог: через сутки, а не прочитался — через пять минут


async def models() -> list[dict]:
    """Каталог моделей доступа коробки `{id, name}`, свежие сверху; ещё не прочитан — алиасы."""
    global REREAD
    if time.time() > REREAD:
        REREAD = time.time() + 300
        try:
            acc = access(None)
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s, s.get(
                    f"{acc['url']}/v1/models?limit=50", headers=headers(acc)) as r:
                r.raise_for_status()
                CATALOG[:] = [{"id": m["id"], "name": (m.get("display_name") or m["id"]).removeprefix("Claude ")}
                              for m in (await r.json())["data"]]
            REREAD = time.time() + 86400
        except Exception as e:
            log.warning("каталог моделей не прочитался: %s", e)
    return CATALOG or [{"id": m, "name": m} for m in ALIASES]


async def latest(model: str) -> str:
    """opus → самая новая модель семейства: алиас самого claude знает только модели своей версии."""
    return next((m["id"] for m in await models() if f"-{model}-" in m["id"]), model)


LIMITS_TTL = 300
RETRIES, PAUSE = 300, 60  # ответ API 429: ждём минуту и повторяем, до 300 раз — около одного окна 5h
_limits: dict[tuple, tuple[float, dict | None]] = {}


async def _subs(s: aiohttp.ClientSession, acc: dict) -> list[dict]:
    """Подписки за ключом из /stats пула: usable — доступные ключу, current — на которой он сейчас,
    until — до какого времени закрыта, windows — как в limits().
    Адрес без /stats или с другим ответом — пусто, карточка обойдётся без имён."""
    try:
        async with s.get(f"{acc['url']}/stats", headers=headers(acc)) as r:
            d = await r.json(content_type=None) if r.status == 200 else {}
        return [{"name": a["name"], "current": d["client"] in a.get("clients", []), "until": a.get("blocked_until"),
                 "windows": [{"name": w, "used": x["used"], "reset": int(datetime.fromisoformat(x["resets"]).timestamp())}
                             for w, x in sorted(a.get("windows", {}).items())]}
                for a in d.get("accounts", []) if a.get("usable")]
    except Exception:  # aiohttp.ClientError, не JSON, другая схема
        return []


async def limits(acc: dict) -> dict | None:
    """Лимиты доступа из заголовков anthropic-ratelimit-unified-* ответа на запрос к Haiku в один
    токен. Отдельного адреса с лимитами нет ни у подписки, ни у пула. Кэш на LIMITS_TTL.
    None — лимитов нет: прямой ключ Anthropic, запрос не делается.
    Иначе {"status": allowed | rejected, "windows": [{"name", "used", "reset"}], "reset", "message"};
    "windows" пустой — адрес лимитов не сообщает. Сбой сети — {"error"}, он не кэшируется.
    Адрес с /stats (пул) добавляет "subs": [{"name", "current", "until", "windows"}] — подписки, доступные ключу."""
    if acc["kind"] == "key" and not acc["host"]:
        return None
    k, now = (acc["url"], acc.get("key") or acc["token"]), time.time()
    if (hit := _limits.get(k)) and now - hit[0] < LIMITS_TTL:
        return hit[1]
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s, s.post(
                f"{acc['url']}/v1/messages", headers=headers(acc),
                json={"model": "claude-haiku-4-5", "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]}) as r:
            h, body = r.headers, await r.json(content_type=None)
            subs = await _subs(s, acc) if acc.get("host") else []
    except Exception as e:  # aiohttp.ClientError, таймаут, не JSON
        return {"error": str(e) or type(e).__name__}
    if r.status not in (200, 429, 503):
        return {"error": f"код {r.status}: {(body or {}).get('error', {}).get('message', '')}"[:300]}
    P = "anthropic-ratelimit-unified-"
    out = {"status": h.get(P + "status", "rejected" if r.status != 200 else "allowed"),
           "windows": [{"name": w, "used": float(h[f"{P}{w}-utilization"]), "reset": int(float(h.get(f"{P}{w}-reset") or 0))}
                       for w in ("5h", "7d") if f"{P}{w}-utilization" in h],
           "reset": int(float(h.get(P + "reset") or 0)) or (int(now) + int(h.get("retry-after") or 60) if r.status != 200 else 0),
           "message": (body or {}).get("error", {}).get("message", "") if r.status != 200 else ""}
    if subs:
        out["subs"] = subs
    _limits[k] = (now, out)
    return out


def settle(state: Path, done: bool) -> None:
    """preflight пишет новое состояние в `<файл>.next`: после удачного прогона оно заменяет
    `<файл>`, после упавшего выбрасывается — следующий прогон начнёт с того же места."""
    for f in state.glob("*.next"):
        f.replace(f.with_suffix("")) if done else f.unlink()


def stale(name: str, days: int) -> set[str]:
    """Сессии на диске, чей журнал не менялся дольше days."""
    return {f.stem for f in claude_dir(name).glob("projects/*/*.jsonl") if f.stat().st_mtime < time.time() - days * 86400}


def forget(name: str, session: str | None) -> None:
    """Файлы сессии claude: журнал, каталог подагентов и session-env. memory/ агента не трогается."""
    if not session:
        return
    d = claude_dir(name)
    for f in d.glob(f"projects/*/{session}.jsonl"):
        f.unlink(missing_ok=True)
    for p in (*d.glob(f"projects/*/{session}"), d / "session-env" / session):
        shutil.rmtree(p, ignore_errors=True)


def iso(day) -> str | None:
    try:
        return str(date.fromisoformat(day))
    except (TypeError, ValueError):
        return None


def parse(text: str) -> dict:
    """JSON-итог из последней строки ответа; нет его — весь текст как сообщение. Нет в нём message — текст над ним."""
    lines = text.strip().splitlines()
    try:
        r = json.loads(lines[-1])
        if isinstance(r, dict) and "title" in r:
            r.setdefault("message", "\n".join(lines[:-1]).strip())
        if isinstance(r, dict) and isinstance(r.get("message"), str) and r.get("status") in ("ok", "need_human", "waiting", "error"):
            tags = r.get("tags") if isinstance(r.get("tags"), list) else []
            task = {k: r[k].strip()[:100] for k in ("key", "task", "title") if isinstance(r.get(k), str) and r[k].strip()}
            return {"status": r["status"], "message": str(r["message"]), "summary": str(r.get("summary", "")),
                    "tags": [str(t)[:40] for t in tags[:10]], "due": iso(r.get("due")), **task}
    except (ValueError, IndexError):
        pass
    return {"status": "ok", "message": text.strip() or "(пустой ответ)", "summary": ""}


async def run(name: str, prompt: str | None, session: str | None,
              opts: dict | None = None, begin=None) -> dict:
    """Один прогон в LXC. prompt=None — запуск по триггеру: preflight, потом PROMPT.md.

    Итог: {"skipped": True} — работы нет; {"events": {ключ: текст}} — новости preflight параллельного агента,
    модель не запускалась; иначе status, message, summary, session, key и
    actions — id действий, предложенных через Gateway. opts — model и effort из панели поверх agent.yaml.
    begin(session) — работа есть, модель сейчас запустится: разговор уже можно показать.
    """
    a = {**load(name), **(opts or {})}
    if a["resident"]:
        raise ValueError("ассистент отвечает только в разговоре, прогонов у него нет")
    acc = access(a["access"])
    # Прогон по триггеру при исчерпанном лимите — не начинать: preflight сдвинул бы курсор впустую.
    if prompt is None and (lim := await limits(acc)) and lim.get("status") == "rejected":
        return {"skipped": True, "rc": 0, "err": "", "closed": lim["message"] or "лимит исчерпан",
                "retry": max(0, lim["reset"] - int(time.time()))}
    a["model"] = await latest(a["model"])
    token = gateway.issue(name, perms_of(a))
    try:
        r = await _run(name, a, acc, token, prompt, session, begin)
    finally:
        actions = gateway.revoke(token)
    if prompt is None:  # курсоры preflight: в силу, только если работа сделана
        settle(a["state"], r.get("status") in ("ok", "need_human", "waiting") or "events" in r or (r.get("skipped") and r["rc"] == 0))
    return {**r, "actions": actions}


def dotenv(p: Path) -> dict[str, str]:
    """KEY=VALUE из .env; пустые строки и # — мимо, кавычки вокруг значения снимаются."""
    out = {}
    for line in p.read_text().splitlines() if p.is_file() else []:
        k, eq, v = line.strip().removeprefix("export ").partition("=")
        if eq and k and not k.startswith("#"):
            out[k.strip()] = v.strip().strip("'\"")
    return out


def folders(a: dict) -> dict[str, tuple[Path, bool]]:
    """Папки фонового агента: путь в контейнере → (каталог коробки, только чтение). По ним — диски и «Файлы» в панели.
    Общее — по тем же путям, что у главного; files/ пишут человек и главный."""
    ws, wdir = a["workspace"], root(a["workspace"])
    out = {"/agent": (a["dir"], True), "/state": (a["state"], False)}
    for d, mode in (("files", "ro"), ("repos", a["repos"])):
        if mode and inside(ws, wdir / d).is_dir():
            out[f"/workspace/{d}"] = (wdir / d, mode == "ro")
    return out


def plan(a: dict, acc: dict, token: str) -> dict:
    """Что нужно claude агента в его контейнере: env, файлы rootfs, диски, cwd и флаги claude без
    промпта. Одно и то же у прогона (_run) и у живого процесса разговора (live). Главный работает в
    /workspace: CLAUDE.md воркспейса — проектный, staff/claude — его CLAUDE_CONFIG_DIR. Фоновый — в /agent."""
    state, wdir = a["state"], root(a["workspace"])
    state.mkdir(parents=True, exist_ok=True)
    # shift в ограниченном проекте запрещён — каталог отдаётся root-у контейнера.
    os.chown(state, ROOT_UID, ROOT_UID)
    env = {"MCP_URL": MCP_URL, "MCP_TOKEN": token, "HOME": "/root", "IS_SANDBOX": "1", "TZ": TZ,
           "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",  # sbin — для apt
           # Сессии claude — в состоянии агента: контейнер одноразовый, --resume нужен потом.
           "CLAUDE_CONFIG_DIR": "/workspace/staff/claude" if a["main"] else "/state/.claude",
           **model_env(acc, not a["resident"])}
    ws = a["workspace"]
    own = dotenv(inside(ws, a["dir"] / ".env"))  # у каждого только свой; у главного — /workspace/.env
    env = {k: v for k, v in own.items() if k not in MODEL_VARS} | env  # служебное — поверх, модель — только из доступа
    # Ретранслятор стоит на GATEWAY: имя нужно для SNI сертификата.
    files = {"/etc/hosts": ("127.0.0.1 localhost\n" + (f"{GATEWAY} {POOL_HOST}\n" if POOL else "")).encode()}
    if a["resident"]:  # рядом с оркестратором: Gateway на localhost
        env["MCP_URL"] = RESIDENT_MCP
    host = lambda p: f"workspaces/{p.relative_to(WS)}"  # путь для Incus: от HOST_DATA_ROOT
    disks = {f"/personal/{d}".rstrip("/"): (f"personal/{d}".rstrip("/"), True) for d in a["notes"]}
    if a["resident"]:  # его тома — у оркестратора в compose
        disks = {}
    elif a["main"]:
        disks["/workspace"] = (host(wdir), False)  # вся рабочая папка: файлы, агенты, их состояние, .env
    else:
        disks |= {path: (host(d), ro) for path, (d, ro) in folders(a).items()}
    if not a["resident"]:
        env |= GIT_SAFE
    flags = ["--model", a["model"], "--max-turns", str(a["limits"]["max_turns"]), "--dangerously-skip-permissions",
             "--settings", json.dumps({"cleanupPeriodDays": CLAUDE_KEEP}),
             "--mcp-config", json.dumps({"mcpServers": mcp_servers(env["MCP_URL"], token, a["permissions"])})]
    if a["effort"]:
        flags += ["--effort", a["effort"]]
    if a["main"]:
        flags += ["--add-dir", BOX, "--append-system-prompt", Path(__file__).with_name("workspace.md").read_text()]
        if not a["resident"]:
            files |= {f"{BOX}/.claude/skills/{f.relative_to(SKILLS)}": f.read_bytes()
                      for f in SKILLS.rglob("*") if f.is_file()}
    if not a["main"] and (md := wdir / "CLAUDE.md").exists() and (common := text(ws, md).strip()):
        flags += ["--append-system-prompt", common]
    return {"env": env, "files": files, "disks": disks, "flags": flags, "cwd": "/workspace" if a["main"] else "/agent",
            "network": a["network"], "image": f"base-{ws}"}


def perms_of(a: dict) -> dict:
    return {**a["permissions"], "workspace": {}} if a["main"] else a["permissions"]


async def _run(name: str, a: dict, acc: dict, token: str, prompt: str | None, session: str | None,
               begin) -> dict:
    from incus import Incus

    lim, state = a["limits"], a["state"]
    deadline = time.monotonic() + lim["timeout_sec"]
    p = plan(a, acc, token)
    env = p["env"]
    if a["notes"]:
        await notes.pull()
    inc = Incus()
    box = None
    try:
        box = await inc.create(name, lim["memory_mb"], p["files"], p["disks"], network=p["network"], image=p["image"])
        if prompt is None:
            prompt = a["prompt"]
            if not a["main"] and (a["dir"] / "preflight.py").exists():
                settle(state, False)  # .next прогона, убитого до settle, — не в силу
                rc, out, err = await inc.exec(box, ["python3", "preflight.py"], env, left(deadline), p["cwd"])
                if rc != 0 or not out.strip():
                    return {"skipped": True, "rc": rc, "err": err[-1500:]}
                if a["parallel"]:  # новости разойдутся по разговорам, каждая — своим прогоном
                    return events(out)
                prompt += f"\n\n{NEWS}\n{out}"
        prompt += RESULT  # и к ответу человека: агент снова решает, ждать ли его
        cmd = ["claude", "-p", "--output-format", "json", *p["flags"]]
        new = session or str(uuid.uuid4())  # номер до старта: оборванный по времени разговор можно продолжить
        cmd += ["--resume" if session else "--session-id", new]
        if begin:
            await begin(new)
        try:
            rc, out, err = await inc.exec(box, cmd, env, left(deadline), p["cwd"], stdin=prompt)
        except TimeoutError:
            return {"status": "error", "summary": "timeout", "session": new,
                    "message": f"Прогон оборван по лимиту (timeout_sec {lim['timeout_sec']})."}
        try:
            res = json.loads(out)
        except ValueError:
            return {"status": "error", "message": f"claude, код {rc}:\n{(err or out)[-1500:]}",
                    "summary": "", "session": session}
        return {**outcome(res, lim), "session": res.get("session_id") or session}
    finally:
        if box:
            await inc.kill(box)
        await inc.close()


def events(out: str) -> dict:
    """Вывод preflight параллельного агента: JSON {ключ: текст}. Другой — ошибка preflight, курсор не сдвигается."""
    try:
        ev = json.loads(out)
    except ValueError:
        ev = None
    if not (isinstance(ev, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in ev.items())):
        return {"skipped": True, "rc": 1, "err": f"preflight: у parallel вывод — JSON {{ключ: текст}}, а пришло: {out[:300]}"}
    ev = {k.strip(): v for k, v in ev.items() if v.strip()}
    return {"events": ev} if ev else {"skipped": True, "rc": 0, "err": ""}


def outcome(res: dict, lim: dict) -> dict:
    """Итог claude (`result` его JSON-вывода) → status, message, summary."""
    if res.get("subtype") == "error_max_turns":
        return {"status": "error", "summary": "max_turns",
                "message": f"Прогон оборван по лимиту (max_turns {lim['max_turns']})."}
    if res.get("is_error") or (res.get("result") or "").startswith("API Error"):  # 429 и прочие ответы API
        return {"status": "error", "summary": "API", "message": (res.get("result") or "claude: ошибка")[:1500],
                "limited": res.get("api_error_status") == 429}
    return parse(res.get("result") or "")


def mcp_servers(url: str, token: str, perms: dict) -> dict:
    """Gateway всем; permissions.browser — ещё Playwright MCP на браузер агента
    через CDP-прокси Gateway (gateway.cdp_*), токен прогона — в пути."""
    servers = {"box": {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}}
    if "browser" in perms:
        servers["browser"] = {"command": "playwright-mcp", "args": [
            "--cdp-endpoint", url.replace("/mcp", f"/cdp/{token}")]}
    return servers


def left(deadline: float) -> int:
    return max(1, int(deadline - time.monotonic()))


def same_workspace(ctx: dict, target: str) -> None:
    """Агент зовёт только агентов своего воркспейса, даже при can_ask: ["*"]. Ассистент — над воркспейсами."""
    idx = index()
    if target in idx and idx[target] != idx.get(ctx["agent"]) and not load(ctx["agent"])["resident"]:
        gateway.audit.warning("отказ %s (%s): %s — из чужого воркспейса %s", ctx["agent"], idx.get(ctx["agent"]), target, idx[target])
        raise gateway.Denied(f"CrossWorkspace: {ctx['agent']} ({idx.get(ctx['agent'])}) → {target} ({idx[target]})")


@gateway.tool("agents", "Передать задачу другому агенту: он отработает её отдельным прогоном в своей теме, "
              "ответа не жди. Письмо передавай координатами (account, folder, uidvalidity, uid) и "
              "одной фразой, что с ним сделать: оригинал он прочитает сам. key — ключ его задачи "
              "(agent_tasks): продолжить её разговор; нет такой — новая с этим ключом.",
              {"agent": {"type": "string"}, "task": {"type": "string"}, "key": {"type": "string"}})
async def dispatch_agent(ctx: dict, args: dict) -> dict:
    import flows  # flows и live импортируют agents
    import live

    target, task = str(args.get("agent", "")), str(args.get("task", "")).strip()
    gateway.require(ctx, "agents", "can_ask", target)
    same_workspace(ctx, target)
    # ponytail: петлю A→B→A держит только can_ask
    if target == ctx["agent"] or target not in names() or not task:
        raise ValueError(f"нельзя передать {target!r}: свой агент, нет такого или пустая задача")
    key = str(args.get("key") or "").strip()[:100]
    tid = await flows.of_key(target, key) if key else None
    if live.is_chat(load(target)):
        await live.send(target, f"Задача от агента {ctx['agent']}:\n{task}", tid)
    else:
        await flows.enqueue(target, task, tid, sender=ctx["agent"])
    return {"queued": target}


@gateway.tool("agents", "Незаконченные задачи агента: ключ, название, что с ней сейчас, статус, когда менялась.",
              {"agent": {"type": "string"}})
async def agent_tasks(ctx: dict, args: dict) -> list:
    import actions

    target = str(args.get("agent", ""))
    if target != ctx["agent"]:
        gateway.require(ctx, "agents", "can_ask", target)
        same_workspace(ctx, target)
    return await actions.q("SELECT key, title AS task, note AS now, due, status, updated_at AS updated FROM threads "
                           "WHERE agent = %s AND key IS NOT NULL AND status <> 'ok' ORDER BY updated_at DESC", target)


@gateway.tool(None, "Прислать человеку файл в Telegram: в личку или тему, куда уходят твои ответы. До 50 МБ. "
              "path — полный путь в твоей папке: /workspace у главного, /state и другие у фонового агента; "
              "из /tmp сначала скопируй туда. caption — подпись, до 1024 знаков.",
              {"path": {"type": "string"}, "caption": {"type": "string"}})
async def send_file(ctx: dict, args: dict) -> dict:
    import flows
    import tg

    a, path = load(ctx["agent"]), str(args.get("path") or "")
    dirs = {"/workspace": root(a["workspace"])} if a["main"] else {p: d for p, (d, _) in folders(a).items()}
    f = next((d / path[len(p) + 1:] for p, d in dirs.items() if path.startswith(p + "/")), None)
    # та же граница, что у панели: «..» и симлинк наружу отдали бы чужой файл
    if not f or not any(f.resolve().is_relative_to(d.resolve()) for d in dirs.values()) or not f.is_file():
        raise ValueError(f"нет файла {path!r}, доступны папки: {', '.join(dirs)}")
    if f.stat().st_size > 50_000_000:
        raise ValueError("файл больше 50 МБ, Telegram его не примет")
    if not (thread := await flows.topic(ctx["agent"])):
        raise ValueError("Telegram не подключён, назови человеку путь: файл откроется в панели")
    await tg.send_file(ctx["agent"], thread, f, str(args.get("caption") or ""))
    return {"sent": path}


def deny(ctx: dict, msg: str):
    gateway.audit.warning("отказ %s: %s", ctx["agent"], msg)
    raise gateway.Denied(msg)


@gateway.tool("workspace", "Последние запуски агентов воркспейса: время, статус, итог, тема. "
              "agent — один агент, нет — все.", {"agent": {"type": "string"}})
async def ws_runs(ctx: dict, args: dict) -> dict:
    import schedules

    idx = index()
    mine = [n for n, w in idx.items() if w == idx[ctx["agent"]]]
    want = [str(args["agent"])] if args.get("agent") else mine
    if not set(want) <= set(mine):
        deny(ctx, f"CrossWorkspace: {want[0]} не из воркспейса {idx[ctx['agent']]}")
    return {n: await schedules.runs(f"agent-{n}", 10) for n in want}


async def cleanup() -> None:
    """После рестарта: контейнеры прерванных прогонов (DBOS повторит их заново) и постоянные
    чат-агентов — их процессы ушли вместе с оркестратором, live поднимет новые."""
    from incus import Incus

    inc = Incus()
    try:
        for n in await inc.names():
            if n.startswith(("run-", "keep-")):
                await inc.kill(n)
    finally:
        await inc.close()
