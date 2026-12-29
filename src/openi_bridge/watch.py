"""Bounded polling for logs, automatic stops and experiment comparisons."""

from __future__ import annotations

import hashlib
import math
import re
import time
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx
from pydantic import StrictBool

from .client import OpenIClient, OpenIError, dump, numeric_task_id
from .operations import _TERMINAL, _bounded, _bounded_result, _summary
from .v4 import _message

__all__ = ["openi_task_follow", "openi_task_guard", "openi_task_compare"]


def _poll(timeout: float, interval: float):
    if not 0 <= timeout <= 86400 or not math.isfinite(interval) or interval <= 0:
        raise ValueError("timeout 须在 0 到 86400 秒之间，interval 须为正数")
    deadline = time.monotonic() + timeout
    while True:
        yield
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(max(interval, 0.2), remaining))


def _new_lines(page, cursor, limit):
    """Use server offsets when available, otherwise match overlapping tail windows."""
    meta = page if isinstance(page, dict) else {}
    content = meta.get("content", meta.get("lines", page))
    rows = content.splitlines() if isinstance(content, str) else content
    if not isinstance(rows, list) or not all(isinstance(row, str) for row in rows):
        raise ValueError("日志响应缺少文本内容")
    end = meta.get("end_line", meta.get("base_line"))
    if type(end) is int and end >= 0:
        old = cursor if isinstance(cursor, int) else None
        rotated = old is not None and end < old
        return ([] if end == old else rows[-limit:]), end, rotated or len(rows) > limit

    # OpenI 4 may return only content. Retain fingerprints, never the raw log in a cursor.
    previous = cursor[5:].split(",") if isinstance(cursor, str) else []
    keys = [hashlib.sha256(row.encode()).hexdigest()[:16] for row in rows]
    overlap = min(len(previous), len(keys))
    while overlap and previous[-overlap:] != keys[:overlap]:
        overlap -= 1
    if not keys:
        return [], cursor, False
    fresh = rows[overlap:]
    return fresh[-limit:], "tail:" + ",".join(keys), bool(previous and not overlap) or len(fresh) > limit


def openi_task_follow(
    task_id: int | str, cursor: str | int | None = None, lines: int = 100,
    timeout: float = 0, interval: float = 2, node_id: str | None = None, file_name: str | None = None,
) -> str:
    """续读日志，传回上次 cursor。超时或进入终态即返回。gap_possible 表示日志可能轮转或有缺口。"""
    identity = numeric_task_id(task_id)
    if isinstance(cursor, str) and cursor.isdecimal():
        cursor = int(cursor)
    if cursor is not None and not (
        (type(cursor) is int and cursor >= 0)
        or (isinstance(cursor, str) and re.fullmatch(r"tail:[0-9a-f]{16}(,[0-9a-f]{16}){0,999}", cursor))
    ):
        raise ValueError("cursor 须为上次返回的日志游标")
    if not 1 <= lines <= 1000:
        raise ValueError("lines 须在 1 到 1000 之间")
    with OpenIClient() as client:
        for _ in _poll(timeout, interval):
            try:
                phase = _summary(client.task_brief(identity))["status"]
                forward = isinstance(cursor, int)
                page = client.task_log(identity, lines=lines, order="asc" if forward else "up",
                                       base_line=cursor if forward else -1, node_id=node_id, file_name=file_name)
            except (OpenIError, httpx.RequestError) as exc:
                code = getattr(exc, "status_code", None)
                retryable = isinstance(exc, httpx.RequestError) or code in (408, 429) or (code or 0) >= 500
                return dump({"ok": False, "cursor": cursor, "retryable": retryable,
                             "error": _message(str(exc), client.creds.token)})
            rows, cursor, gap = _new_lines(page, cursor, lines)
            terminal = phase in _TERMINAL
            if rows or terminal or gap:
                break
        return dump({"ok": True, "task_id": identity, "status": phase, "terminal": terminal,
                     "lines": [_message(row, client.creds.token) for row in rows],
                     "cursor": cursor, "gap_possible": gap, "has_more": forward and len(rows) == lines})


def _nonnegative(value):
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return value
    return None


def _duration(task: dict, phase: str):
    for key in ("duration_seconds", "running_seconds"):
        seconds = _nonnegative(task.get(key))
        if seconds is not None:
            return seconds
    formatted = str(task.get("formatted_duration") or "").strip()
    match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)", formatted)
    if match:
        h, m, s = map(int, match.groups())
        return 3600 * h + 60 * m + s
    if formatted:
        match = re.fullmatch(r"(?:(\d+)(?:d|天)\s*)?(?:(\d+)(?:h|小时)\s*)?"
                             r"(?:(\d+)(?:m|分钟|分)\s*)?(?:(\d+(?:\.\d+)?)(?:s|秒))?", formatted)
        if match:
            return sum(float(v or 0) * unit for v, unit in zip(match.groups(), (86400, 3600, 60, 1)))
    start = task.get("start_time")
    stamp = _nonnegative(start)
    if stamp is None and isinstance(start, str):
        try:
            dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
            if dt.tzinfo:
                stamp = dt.timestamp()
        except ValueError:
            pass
    if phase == "RUNNING" and stamp and stamp > 0:
        stamp = stamp / 1000 if stamp > 1e12 else stamp
        return _nonnegative(time.time() - stamp)
    return None


def _metrics(detail: dict) -> dict:
    phase = _summary(detail)["status"]
    task = detail.get("task", detail)
    cost = task.get("cost", detail.get("cost"))
    if isinstance(cost, dict):
        cost = None if cost.get("status") == "unavailable" else cost.get("amount")
    return {"status": phase, "terminal": phase in _TERMINAL,
            "points": _nonnegative(cost), "duration_seconds": _duration(task, phase)}


def openi_task_guard(
    task_id: int | str, budget: float | None = None, max_hours: float | None = None,
    confirm: StrictBool = False, timeout: float = 0, interval: float = 5,
) -> str:
    """在本次调用内监控已扣积分或运行小时，任一达到阈值且 confirm=true 就停止并回读。

    默认只检查一次。正数 timeout 指定守护秒数，调用结束后不继续守护。平台结算可能延迟。
    """
    identity = numeric_task_id(task_id)
    limits = {"points": budget, "duration_seconds": max_hours}
    supplied = {k: v for k, v in limits.items() if v is not None}
    if not supplied or any(not _nonnegative(v) for v in supplied.values()):
        raise ValueError("budget 和 max_hours 至少指定一项，均须为正数")
    thresholds = {k: Decimal(str(v)) * (3600 if k == "duration_seconds" else 1) for k, v in supplied.items()}
    with OpenIClient() as client:
        for _ in _poll(timeout, interval):
            metrics = _metrics(client.task(identity))
            missing = [k for k in thresholds if metrics[k] is None]
            reached = [k for k, v in thresholds.items() if k not in missing and Decimal(str(metrics[k])) >= v]
            report = dict(task_id=identity, **metrics, dry_run=confirm is not True, triggered=reached,
                          unavailable=missing, stopped=False, ok=True)
            if metrics["terminal"] or metrics["status"] == "STOPPING":
                return dump(report)
            if reached:
                if confirm is True:
                    result = client.task_action_verified("stop", identity)
                    report.update(ok=result["ok"], stopped=result["ok"],
                                  action_result=_bounded_result(result, client.creds.token))
                return dump(report)
    if missing:
        return dump({**report, "ok": False, "timed_out": timeout > 0,
                     "error": "平台暂未提供守护所需的计费或时长数据"})
    return dump({**report, "timed_out": timeout > 0})


_CONFIG = (
    "job_type", "compute_source", "spec_id", "work_server_number", "image_id", "external_image_url",
    "repo_full_name", "repo_branch_name", "repo_commit_id", "repo_boot_file", "repo_boot_file_args",
    "dataset_list", "pretrain_model_list", "internet_required", "time_limit_hours", "endpoint", "port",
)


def _loss(data):
    rows = data.get("loss", []) if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    values = [r.get("loss") if isinstance(r, dict) else r for r in rows]
    values = [v for v in values if type(v) in (int, float) and math.isfinite(v)]
    return {"last": values[-1], "min": min(values), "samples": len(values)} if values else None


def openi_task_compare(task_ids: list[int | str]) -> str:
    """对比 2 到 10 个任务的配置、提交、耗时、费用与 loss，保留单项错误。"""
    ids = list(dict.fromkeys(numeric_task_id(t) for t in task_ids))
    if not 2 <= len(ids) <= 10 or len(task_ids) > 10:
        raise ValueError("请提供 2 到 10 个不同的任务 ID")
    results: list[dict[str, Any]] = []
    with OpenIClient() as client:
        for identity in ids:
            try:
                detail = client.task(identity)
                metrics = _metrics(detail)
                task = detail.get("task", detail)
                config = {k: _bounded(task[k], client.creds.token) for k in _CONFIG if k in task}
                spec = task.get("spec") or {}
                config.setdefault("spec_id", spec.get("spec_id", spec.get("id")))
                row = dict(task_id=identity, ok=True, config=config, **metrics)
                try:
                    row["loss"] = _loss(client.task_loss(identity))
                except (OpenIError, httpx.RequestError) as exc:
                    row.update(loss=None, loss_error=_message(str(exc), client.creds.token))
            except (OpenIError, httpx.RequestError, ValueError) as exc:
                row = dict(task_id=identity, ok=False, error=_message(str(exc), client.creds.token))
            results.append(row)
    good = [r for r in results if r["ok"]]
    differences = {k: {str(r["task_id"]): r["config"].get(k) for r in good}
                   for k in _CONFIG if any(r["config"].get(k) != good[0]["config"].get(k) for r in good[1:])}
    return dump({"ok": len(good) == len(ids), "partial": bool(good) and (
        len(good) != len(ids) or any("loss_error" in r for r in good)),
        "tasks": results, "differences": differences})
