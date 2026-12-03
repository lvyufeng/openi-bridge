"""Local receipts for disposable tasks, locked for the lifetime of their owner."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator
from uuid import uuid4

from .auth import Credentials, token_file
from .client import OpenIError, created_task_id

# The first byte is reserved for the Windows lock.
RECEIPT_OFFSET = 1


def lease_directory(creds: Credentials) -> Path:
    scope = json.dumps([creds.endpoint, creds.token]).encode("utf-8")
    return token_file().parent / "task-leases" / hashlib.sha256(scope).hexdigest()


@dataclass(frozen=True)
class TaskIntent:
    repo: str
    task_name: str


class TaskLease:
    def __init__(self, handle: BinaryIO) -> None:
        self._handle = handle

    def _write_record(self, record: dict[str, str | int]) -> None:
        self._handle.write(json.dumps(record).encode("utf-8") + b"\n")
        self._handle.truncate()
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def prepare(self, intent: TaskIntent) -> None:
        self._handle.seek(RECEIPT_OFFSET)
        self._write_record({"repo": intent.repo, "task_name": intent.task_name})

    def remember(self, task_id: str | int) -> None:
        self._handle.seek(RECEIPT_OFFSET)
        first = self._handle.readline()
        record = json.loads(first) if first else None
        if not isinstance(record, dict) or "task_name" not in record:
            self._handle.seek(RECEIPT_OFFSET)
        # Leave the intent intact if writing the ID is interrupted.
        self._write_record({"task_id": task_id})

    def read(self) -> tuple[TaskIntent | None, str | int | None]:
        self._handle.seek(RECEIPT_OFFSET)
        first = self._handle.readline()
        if not first:
            return None, None
        record = json.loads(first)
        if not isinstance(record, dict) or "task_name" not in record:
            return None, created_task_id(record)
        repo, name = record.get("repo"), record["task_name"]
        if not isinstance(repo, str) or not repo or not isinstance(name, str) or not name:
            raise OpenIError("任务提交记录缺少仓库或任务名。")
        receipt = self._handle.readline()
        task_id = created_task_id(json.loads(receipt)) if receipt.endswith(b"\n") else None
        return TaskIntent(repo, name), task_id

    def clear(self) -> None:
        # Clear the receipt while locked so a competing reaper sees it as empty.
        self._handle.truncate(RECEIPT_OFFSET)


def _lock_file(handle: BinaryIO, *, wait: bool) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
            msvcrt.locking(handle.fileno(), mode, 1)
        else:
            import fcntl

            mode = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle, mode)
    except OSError as exc:
        if wait or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise
        return False
    return True


@contextmanager
def open_lease(path: Path, *, create: bool = False) -> Iterator[TaskLease | None]:
    try:
        handle = path.open("x+b" if create else "r+b")
    except FileNotFoundError:
        if create:
            raise
        yield None
        return

    remove = False
    try:
        with handle:
            if not _lock_file(handle, wait=create):
                yield None
                return
            # An empty file may be a new lease whose owner has yet to lock it.
            had_receipt = handle.seek(0, os.SEEK_END) > RECEIPT_OFFSET
            try:
                yield TaskLease(handle)
            finally:
                remove = (create or had_receipt) and handle.seek(0, os.SEEK_END) <= RECEIPT_OFFSET
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        if remove:
            # Windows can refuse an unlink while another process has the empty
            # file open. An empty receipt is safe to leave behind.
            with suppress(OSError):
                path.unlink(missing_ok=True)


@contextmanager
def new_lease(creds: Credentials) -> Iterator[TaskLease]:
    directory = lease_directory(creds)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open_lease(directory / f"{uuid4().hex}.json", create=True) as lease:
        assert lease is not None
        yield lease
