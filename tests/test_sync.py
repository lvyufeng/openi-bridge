"""Jupyter Contents fixture with only disposable Python source files."""

import json
import posixpath
from urllib.parse import unquote

import pytest
from openi.services import remote_files as files

from openi_bridge.sync import openi_task_sync


@pytest.fixture
def tree(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "synthetic")
    monkeypatch.setattr(files, "resolve_connection", lambda **kw: "https://example.invalid")
    entries = {"": {"type": "directory"}}
    puts = []

    class Contents:
        def __init__(self, url):
            pass

        def wait_ready(self, timeout):
            pass

        def close(self):
            pass

        def request(self, method, url, body=None, **kw):
            path = unquote(url.split("?")[0].removeprefix("/api/contents/"))
            if method == "PUT":
                assert entries[posixpath.dirname(path)]["type"] == "directory"
                puts.append(path)
                entries[path] = body
                return body
            assert method == "GET"
            if path not in entries:
                assert kw.get("allow_missing")
                return None
            meta = entries[path]
            if meta["type"] == "directory":
                children = [{"type": row["type"], "name": posixpath.basename(key)}
                            for key, row in entries.items() if key and posixpath.dirname(key) == path]
                return dict(meta, content=children)
            return meta

    monkeypatch.setattr(files, "JupyterClient", Contents)
    return entries, puts


def sync(root, **options):
    return json.loads(openi_task_sync(5, str(root), "project/src", **options))


def test_preview_incremental_and_download(tree, tmp_path):
    entries, puts = tree
    src = tmp_path / "source"
    path = src / "a" / "b.py"
    path.parent.mkdir(parents=True)
    path.write_text("x=1\n")
    (src / "skip.py").write_text("x=2\n")
    (src / ".git").mkdir()
    (src / ".git" / "ignore.py").touch()
    flags = {"exclude": ["skip*"]}
    preview = sync(src, **flags)
    assert preview["files"] == ["a/b.py"] and preview["dry_run"] and not puts
    report = sync(src, **flags, confirm=True)
    assert report["transferred"] == ["a/b.py"]
    assert puts == ["project", "project/src", "project/src/a", "project/src/a/b.py"]
    puts.clear()
    assert sync(src, **flags, confirm=True)["unchanged"] == 1 and not puts
    path.write_text("x=2\n")
    assert sync(src, **flags, confirm=True)["conflicts"] == ["a/b.py"] and not puts
    assert sync(src, **flags, confirm=True, overwrite=True)["ok"]
    assert puts == ["project/src/a/b.py"]
    dest = tmp_path / "download"
    assert sync(dest, direction="download")["files"] == ["a/b.py"]
    assert not dest.exists()
    assert sync(dest, direction="download", confirm=True)["ok"]
    assert (dest / "a/b.py").read_text() == "x=2\n"
    assert sync(dest, direction="download", confirm=True)["unchanged"] == 1
    (dest / "extra.py").touch()
    (dest / "a/b.py").write_text("x=3\n")
    assert not sync(dest, direction="download", confirm=True)["ok"]
    assert (dest / "a/b.py").read_text() == "x=3\n"
    assert sync(dest, direction="download", confirm=True, overwrite=True)["ok"]
    assert (dest / "extra.py").exists() and (dest / "a/b.py").read_text() == "x=2\n"


def test_sync_rejects_unsafe_targets(tree, tmp_path):
    entries, puts = tree
    for path in ("../src", "/abs", "a/../src", "c:\\other"):
        with pytest.raises(ValueError):
            openi_task_sync(7, str(tmp_path), path, confirm=True)
    (tmp_path / "loop").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="符号"):
        sync(tmp_path, confirm=True)
    assert not puts
    entries.update({"project/src": {"type": "directory"}, "project/src/..": {"type": "directory"}})
    with pytest.raises(ValueError):
        sync(tmp_path, direction="download", confirm=True)


def test_resume_only_remaining_files(monkeypatch, tree, tmp_path):
    entries, puts = tree
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text("pass\n")
    original = files.file_upload_body

    def interrupted(path):
        if path.name == "b.py":
            raise OSError("interrupted")
        return original(path)

    monkeypatch.setattr(files, "file_upload_body", interrupted)
    result = sync(tmp_path, confirm=True)
    assert not result["ok"] and result["transferred"] == ["a.py"]
    monkeypatch.setattr(files, "file_upload_body", original)
    assert sync(tmp_path, confirm=True)["transferred"] == ["b.py"]
