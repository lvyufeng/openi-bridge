"""Incremental, one-way code sync via OpenI's Jupyter Contents client."""

from __future__ import annotations

import fnmatch
import hashlib
import posixpath
from pathlib import Path, PureWindowsPath

from pydantic import StrictBool

from .auth import resolve_credentials
from .client import dump, numeric_task_id

__all__ = ["openi_task_sync"]

_LIMIT = 1000
_IGNORE = {".git", ".ipynb_checkpoints", "__pycache__"}


def _name(value: str) -> str:
    if (not isinstance(value, str) or not value or value in (".", "..")
            or any(c in value for c in "/\\\0") or PureWindowsPath(value).drive):
        raise ValueError("同步目录中含无效文件名")
    return value


def _local(path: Path) -> Path:
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise ValueError("同步不跟随本地符号链接")
    if path.exists() and not (path.is_dir() or path.is_file()):
        raise ValueError("仅支持普通文件和目录")
    return path


def _get(client, path, content=False, missing=False):
    from openi.services import remote_files as files

    return client.request(
        "GET", files.contents_url(path) + ("?content=1" if content else "?content=0&hash=1"),
        allow_missing=missing, max_response_bytes=files.MAX_CONTENTS_BYTES,
    )


def _remote_bytes(client, path: str) -> bytes:
    from openi.services import remote_files as files

    content = files.download_bytes(_get(client, path, content=True))
    files.check_file_size(len(content))
    return content


def _same(client, path: str, local: Path, meta: dict) -> bool:
    from openi.services import remote_files as files

    size = local.stat().st_size
    files.check_file_size(size)
    if meta["type"] == "notebook":
        data = files.download_bytes(files.file_upload_body(local)[0])
    else:
        if meta.get("size") is not None and size != meta["size"]:
            return False
        data = local.read_bytes()
        if meta.get("hash_algorithm") == "sha256" and meta.get("hash"):
            return hashlib.sha256(data).hexdigest() == meta["hash"]
    return data == _remote_bytes(client, path)


def _inventory(client, root: Path, remote: str, upload: bool, patterns: list[str]):
    from openi.services import remote_files as files

    if upload and not root.is_dir():
        raise ValueError("上传源须为本地目录")
    if not upload and root.exists() and not root.is_dir():
        raise ValueError("下载目标须为本地目录")
    # Traverse the source only. Never remove extra entries on the other side.
    pending = [""]
    entries = []
    while pending:
        folder = pending.pop()
        local = _local(root / folder)
        path = posixpath.join(remote, folder) if folder else remote
        if upload:
            children = ((_name(p.name), p.is_dir()) for p in local.iterdir())
        else:
            tree = _get(client, path, content=True)
            if not tree or tree.get("type") != "directory" or not isinstance(tree.get("content"), list):
                raise ValueError("远端目录不存在或无法列出")
            children = []
            for entry in tree["content"]:
                if entry.get("type") not in ("directory", "file", "notebook"):
                    raise ValueError("远端含不支持的文件类型")
                children.append((_name(entry.get("name")), entry["type"] == "directory"))
        seen = set()
        for name, directory in children:
            rel = posixpath.join(folder, name)
            if name in _IGNORE or any(fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(name, pat)
                                      for pat in patterns):
                continue
            if name in seen or len(entries) >= _LIMIT or rel.count("/") >= 64:
                raise ValueError("同步目录条目重复、超过 1000 项或深度超过 64 层")
            seen.add(name)
            item = _local(root / rel)
            if upload and not directory:
                files.check_file_size(item.stat().st_size)
            if directory:
                pending.append(rel)
            entries.append((rel, directory))
    return sorted(entries)


def _sync(client, local, remote, upload, patterns, overwrite, confirm):
    from openi.services import remote_files as files

    entries = _inventory(client, local, remote, upload, patterns)
    folders = []
    changes = []
    conflicts = []
    unchanged = 0
    if upload:
        prefix = ""
        for part in remote.split("/") if remote else ():
            prefix = posixpath.join(prefix, part)
            meta = _get(client, prefix, missing=True)
            if meta is None:
                folders.append(prefix)
            elif meta.get("type") != "directory":
                raise ValueError("远端目标路径包含非目录条目")
    elif not local.exists():
        folders.append("")
    for rel, directory in entries:
        target = _local(local / rel)
        path = posixpath.join(remote, rel)
        meta = _get(client, path, missing=upload)
        exists = meta is not None if upload else target.exists()
        if not upload and not meta:
            raise ValueError("远端文件在扫描期间消失")
        if directory:
            if not exists:
                folders.append(path if upload else rel)
            elif (meta.get("type") != "directory" if upload else not target.is_dir()):
                conflicts.append(rel)
            continue
        if meta is not None:
            if meta.get("type") not in ("file", "notebook"):
                conflicts.append(rel)
                continue
            if meta.get("size") is not None:
                files.check_file_size(meta["size"])
        if exists:
            if not target.is_file():
                conflicts.append(rel)
                continue
            if _same(client, path, target, meta):
                unchanged += 1
                continue
            if not overwrite:
                conflicts.append(rel)
                continue
        changes.append(rel)
    report = dict(ok=not conflicts, dry_run=not confirm, files=changes, directories=folders,
                  unchanged=unchanged, conflicts=conflicts, transferred=[])
    if conflicts:
        report["error"] = "检测到目标冲突，未写入任何文件。确认需要覆盖同名文件后可指定 overwrite=true"
    if not confirm or conflicts:
        return report
    try:
        for folder in folders:
            if upload:
                client.request("PUT", files.contents_url(folder), {"type": "directory"})
            else:
                _local(local / folder).mkdir(exist_ok=True, parents=True)
        for rel in changes:
            target = _local(local / rel)
            path = posixpath.join(remote, rel)
            if upload:
                if not overwrite and _get(client, path, missing=True) is not None:
                    raise ValueError("计划生成后目标出现同名文件")
                body, _ = files.file_upload_body(target)
                client.request("PUT", files.contents_url(path), body)
            else:
                files.write_local_file(target, _remote_bytes(client, path), overwrite)
            report["transferred"].append(rel)
    except (OSError, ValueError, files.TaskError) as exc:
        report.update(ok=False, error=f"同步中断（{type(exc).__name__}），可重新预览后续传")
    return report


def openi_task_sync(
    task_id: int | str, local_dir: str, remote_dir: str, direction: str = "upload",
    exclude: list[str] | None = None, overwrite: StrictBool = False, confirm: StrictBool = False,
) -> str:
    """递归同步代码目录。upload 上传，download 下载。默认只预览，confirm=true 执行。

    remote_dir 相对 Jupyter 根目录。exclude 可按相对路径或文件名匹配 glob。
    比较内容，保留目标独有文件，覆盖变更另需 overwrite=true。最多 1000 项，每个文件 100 MB。
    """
    from openi.services import remote_files as files

    identity = numeric_task_id(task_id)
    if direction not in ("upload", "download") or not local_dir.strip():
        raise ValueError("须指定有效本地目录和 upload 或 download")
    local = _local(Path(local_dir).expanduser().absolute())
    remote = "" if remote_dir in ("", ".") else "/".join(_name(p) for p in remote_dir.rstrip("/").split("/"))
    creds = resolve_credentials()
    if not creds.has_token:
        raise ValueError("NO_TOKEN: 请先运行 openi-bridge login")
    url = files.resolve_connection(task_id=identity, token=creds.token, endpoint=creds.endpoint)
    client = files.JupyterClient(url)
    try:
        client.wait_ready(30)
        result = _sync(client, local, remote, direction == "upload", exclude or [],
                       overwrite is True, confirm is True)
        return dump({"task_id": identity, "direction": direction, **result})
    finally:
        client.close()
