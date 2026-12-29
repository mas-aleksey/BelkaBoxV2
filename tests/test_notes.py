"""notes.write на локальном bare-репо вместо GitHub: python3 tests/test_notes.py."""

import asyncio
import datetime
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
tmp = Path(tempfile.mkdtemp())
os.environ.update(PERSONAL_DIR=str(tmp / "clone"), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
import gateway  # noqa: E402
import notes  # noqa: E402


def sh(*a: str, cwd: Path = tmp) -> str:
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout


sh("git", "init", "-q", "--bare", "-b", "main", "origin.git")
sh("git", "clone", "-q", "origin.git", "other")
other = tmp / "other"
for d in ("purchases", "careers", "family"):
    (other / d).mkdir()
    (other / d / "a.md").write_text("---\ndescription: x\nupdated: 2020-01-01\n---\nстрока\n")
(other / "purchases" / "out").symlink_to(tmp)
sh("git", "add", ".", cwd=other)
sh("git", "commit", "-qm", "init", cwd=other)
sh("git", "push", "-q", "origin", "main", cwd=other)
sh("git", "clone", "-q", "origin.git", "clone")
clone = tmp / "clone"

ctx = {"agent": "mail", "perms": {"notes": {"read": ["purchases/*"], "write": ["purchases/*"]}}}


async def denied(args: dict) -> str:
    try:
        await notes.notes_write(ctx, args)
    except gateway.Denied as e:
        return str(e)
    raise AssertionError(f"прошло: {args}")


def origin(path: str) -> str:
    return sh("git", "--git-dir", "origin.git", "show", f"main:{path}")


def other_push(path: str, text: str) -> None:
    sh("git", "pull", "-q", "--rebase", cwd=other)
    (other / path).write_text(text)
    sh("git", "commit", "-qam", "other", cwd=other)
    sh("git", "push", "-q", cwd=other)


async def main() -> None:
    assert notes.read_dirs({"notes": {"read": ["purchases/*", "careers/*"]}}) == ["purchases", "careers"]
    assert notes.read_dirs({"notes": {"read": ["*"]}}) == [""]
    assert notes.read_dirs({}) == []
    for p in ("../x", "family/*.md", ".git", "nope/*", "/etc"):
        try:
            notes.read_dirs({"notes": {"read": [p]}})
            raise AssertionError(p)
        except ValueError:
            pass

    # Запись: коммит в origin, updated — сегодня.
    r = await notes.notes_write(ctx, {"path": "purchases/a.md", "content": "---\nupdated: 2020-01-01\n---\nновое\n"})
    assert r["commit"] and "новое" in origin("purchases/a.md"), r
    assert f"updated: {datetime.date.today()}" in origin("purchases/a.md")
    assert (await notes.notes_write(ctx, {"path": "purchases/a.md", "content": (clone / "purchases/a.md").read_text()})
            )["commit"] is None  # без изменений — без коммита

    # Вне write_paths, выход из клона, .git, симлинк наружу.
    assert "notes.write" in await denied({"path": "family/a.md", "content": "x"})
    for p in ("../x.md", "purchases/../../x.md", ".git/config", "/etc/passwd"):
        assert "вне personal" in await denied({"path": p, "content": "x"}), p
    assert "за пределы" in await denied({"path": "purchases/out/x.md", "content": "x"})
    assert not (tmp / "x.md").exists() and not sh("git", "status", "--porcelain", cwd=clone)

    git = notes.git

    async def racing(*a: str) -> str:  # чужой пуш между нашими pull и push
        if a[0] == "push" and race:
            other_push(*race.pop())
        return await git(*a)

    notes.git = racing
    # Чужая правка другого файла — rebase проходит, оба изменения в origin.
    race = [("careers/a.md", "чужое\n")]
    r = await notes.notes_write(ctx, {"path": "purchases/a.md", "content": "наше\n"})
    assert origin("purchases/a.md") == "наше\n" and origin("careers/a.md") == "чужое\n", r

    # Чужая правка того же файла — rebase --abort, клон = origin, ошибка агенту.
    race = [("purchases/a.md", "чужое 2\n")]
    try:
        await notes.notes_write(ctx, {"path": "purchases/a.md", "content": "наше 2\n"})
        raise AssertionError("конфликт прошёл")
    except RuntimeError as e:
        assert "pull" in str(e), e
    assert origin("purchases/a.md") == "чужое 2\n"
    assert (clone / "purchases/a.md").read_text() == "чужое 2\n"
    assert not sh("git", "status", "--porcelain", cwd=clone)
    assert sh("git", "rev-parse", "HEAD", cwd=clone) == sh("git", "--git-dir", "origin.git", "rev-parse", "main")
    notes.git = git

    # Новый файл в новой подпапке; через Gateway — как вызов агента.
    tok = gateway.issue("mail", ctx["perms"])
    out = await gateway.call(gateway.RUNS[tok], "tools/call", {"name": "notes_write", "arguments": {
        "path": "purchases/new/b.md", "content": "b\n", "message": "b"}})
    assert not out.get("isError") and origin("purchases/new/b.md") == "b\n", out
    print("ok")


asyncio.run(main())
