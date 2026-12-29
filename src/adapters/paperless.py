"""Документы Paperless: найти, прочитать, взять файл. Токен — `PAPERLESS_<АГЕНТ>_KEY` в keys.env воркспейса,
папки — `permissions.paperless.folders`: `["Доки Семья/*", Здоровье]`, `["*"]` — все и документы без папки."""

import asyncio
import fnmatch
import json
import os
import urllib.parse
import urllib.request

import agents
import gateway

URL = os.environ.get("PAPERLESS_URL", "")


def _get(agent: str, path: str) -> bytes:
    r = urllib.request.Request(f"{URL}/api/{path}", headers={"Authorization": "Token " + gateway.key(agent, "PAPERLESS")})
    with urllib.request.urlopen(r, timeout=60) as x:
        return x.read()


def _folders(agent: str) -> dict[int, str]:
    return {p["id"]: p["name"] for p in json.loads(_get(agent, "storage_paths/?page_size=1000"))["results"]}


def _brief(d: dict, names: dict[int, str]) -> dict:
    return {"id": d["id"], "title": d["title"], "date": d["created"][:10], "folder": names.get(d["storage_path"], ""),
            "file": d["original_file_name"], "link": f"{URL}/documents/{d['id']}/details"}


def _search(ctx: dict, args: dict) -> dict:
    names, pats = _folders(ctx["agent"]), (ctx["perms"].get("paperless") or {}).get("folders") or []
    q = {"query": args["query"], "page_size": int(args.get("limit") or 10)}
    if "*" not in pats:  # пустой список id Paperless принял бы за «без фильтра»
        q["storage_path__id__in"] = ",".join(str(i) for i, n in names.items() if any(fnmatch.fnmatchcase(n, p) for p in pats)) or "0"
    r = json.loads(_get(ctx["agent"], "documents/?" + urllib.parse.urlencode(q)))
    return {"count": r["count"], "documents": [_brief(d, names) for d in r["results"]]}


def _doc(ctx: dict, args: dict) -> tuple[dict, dict]:
    d, names = json.loads(_get(ctx["agent"], f"documents/{int(args['id'])}/")), _folders(ctx["agent"])
    gateway.require(ctx, "paperless", "folders", names.get(d["storage_path"], ""))
    return d, _brief(d, names)


def _file(ctx: dict, args: dict) -> dict:
    d, brief = _doc(ctx, args)
    dst, path = agents.upload(agents.index()[ctx["agent"]], d["original_file_name"] or f"{d['id']}.pdf")
    dst.write_bytes(_get(ctx["agent"], f"documents/{d['id']}/download/?original=true"))
    return brief | {"path": path}


ID = {"id": {"type": "integer"}}


@gateway.tool("paperless", "Найти документы человека в Paperless по названию и тексту: паспорта, договоры, счета, справки. "
              "Нет находок — другое слово, язык документа или меньше слов.",
              {"query": {"type": "string"}, "limit": {"type": "integer", "description": "по умолчанию 10"}})
async def search_documents(ctx: dict, args: dict) -> dict:
    return await asyncio.to_thread(_search, ctx, args)


@gateway.tool("paperless", "Документ Paperless целиком: распознанный текст.", ID)
async def read_document(ctx: dict, args: dict) -> dict:
    d, brief = await asyncio.to_thread(_doc, ctx, args)
    return brief | {"text": d["content"]}


@gateway.tool("paperless", "Скачать исходный файл документа Paperless, ответ — путь к нему.", ID)
async def get_document(ctx: dict, args: dict) -> dict:
    return await asyncio.to_thread(_file, ctx, args)
