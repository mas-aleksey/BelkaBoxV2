"""Paperless через Gateway: агент ищет, читает и скачивает только документы своих папок."""

import json
import os

import box
from aiohttp import web
from box import tool

os.environ["PAPERLESS_A_KEY"] = "pk"
import agents  # noqa: E402
import gateway  # noqa: E402
from adapters import paperless  # noqa: E402, F401

box.agent("w", "a")
box.write("w/workspace.yaml", "title: W\n")
FOLDERS = {1: "Дом/Аренда", 2: "Работа/ИП", 3: "Здоровье"}
DOCS = {i: {"id": i, "title": f"d{i}", "created": "2026-01-02", "storage_path": p, "original_file_name": f"../{i}.pdf",
            "content": "текст"} for i, p in ((10, 1), (20, 2), (30, None))}


async def api(r):
    assert r.headers["Authorization"] == "Token pk"
    match r.match_info["p"].split("/"):
        case "storage_paths", _:
            return web.json_response({"results": [{"id": i, "name": n} for i, n in FOLDERS.items()]})
        case "documents", "":  # как Paperless: пустой список id — без фильтра
            ids = r.query.get("storage_path__id__in")
            found = [d for d in DOCS.values() if not ids or str(d["storage_path"]) in ids.split(",")]
            return web.json_response({"count": len(found), "results": found})
        case "documents", i, "download", _:
            return web.Response(body=b"%PDF")
        case "documents", i, _:
            return web.json_response(DOCS[int(i)])

box.routes.append(web.get("/paperless/api/{p:.*}", api))


async def test():
    await box.network()
    await gateway.start()
    token = lambda *folders: gateway.issue("a", {"paperless": {"folders": list(folders)}})
    home = token("Дом/*", "Здоровье")

    async def call(token, name, **args):
        err, text = await tool(token, name, **args)
        assert not err, text
        return json.loads(text)

    for t, ids in ((home, [10]), (token(), []), (token("Нет такой"), []), (gateway.issue("a", {"paperless": {}}), []), (token("*"), [10, 20, 30])):
        assert [d["id"] for d in (await call(t, "search_documents", query="договор"))["documents"]] == ids
    doc = await call(home, "read_document", id=10)
    assert (doc["text"], doc["folder"]) == ("текст", "Дом/Аренда"), doc
    path = (await call(home, "get_document", id=10))["path"]
    assert path.startswith("/workspace/files/uploads/") and path.endswith("-10.pdf"), path
    assert (agents.root("w") / path.removeprefix("/workspace/")).read_bytes() == b"%PDF"
    for name in ("read_document", "get_document"):
        for i in (20, 30):  # чужая папка и документ без папки
            err, text = await tool(home, name, id=i)
            assert err and "PermissionDenied" in text, text
    assert (await call(token("*"), "read_document", id=30))["folder"] == ""

box.run(test)
