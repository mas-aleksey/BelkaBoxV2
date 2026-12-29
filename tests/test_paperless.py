"""Папки Paperless: чужая папка не находится, не читается и не скачивается. Без сети: python3 tests/test_paperless.py."""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import agents  # noqa: E402
import gateway  # noqa: E402
from adapters import paperless  # noqa: E402

agents.WS = Path(tempfile.mkdtemp())
agents.index = lambda: {"a": "w"}
FOLDERS = {1: "Дом/Аренда", 2: "Работа/ИП", 3: "Здоровье"}
DOCS = {i: {"id": i, "title": f"d{i}", "created": "2026-01-02", "storage_path": p, "original_file_name": f"../{i}.pdf",
            "content": "текст"} for i, p in ((10, 1), (20, 2), (30, None))}
ASKED = []


def get(agent, path):
    u = urlsplit(path)
    if u.path == "storage_paths/":
        return json.dumps({"results": [{"id": i, "name": n} for i, n in FOLDERS.items()]}).encode()
    if u.path == "documents/":
        ASKED.append(parse_qs(u.query))
        return json.dumps({"count": 1, "results": [DOCS[10]]}).encode()
    return b"%PDF" if "download" in path else json.dumps(DOCS[int(u.path.split("/")[1])]).encode()


paperless._get = get


async def main():
    ctx = lambda *f: {"agent": "a", "perms": {"paperless": {"folders": list(f)}}}
    home = ctx("Дом/*", "Здоровье")
    r = await paperless.search_documents(home, {"query": "договор"})
    assert ASKED.pop()["storage_path__id__in"] == ["1,3"] and r["documents"][0]["folder"] == "Дом/Аренда", r
    for none in (ctx(), ctx("Нет такой"), {"agent": "a", "perms": {"paperless": {}}}):
        await paperless.search_documents(none, {"query": "x"})
        assert ASKED.pop()["storage_path__id__in"] == ["0"]
    await paperless.search_documents(ctx("*"), {"query": "x"})
    assert "storage_path__id__in" not in ASKED.pop()

    assert (await paperless.read_document(home, {"id": 10}))["text"] == "текст"
    path = (await paperless.get_document(home, {"id": 10}))["path"]
    assert path.startswith("/workspace/files/uploads/") and path.endswith("-10.pdf")
    assert (agents.root("w") / path.removeprefix("/workspace/")).read_bytes() == b"%PDF"
    for tool in (paperless.read_document, paperless.get_document):
        for i in (20, 30):  # чужая папка и документ без папки
            try:
                await tool(home, {"id": i})
                raise AssertionError(f"документ {i} отдан")
            except gateway.Denied:
                pass
    assert (await paperless.read_document(ctx("*"), {"id": 30}))["folder"] == ""


asyncio.run(main())
print("ok")
