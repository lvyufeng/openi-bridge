"""Bounded task observation and explicit, verified batch actions."""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from pydantic import StrictBool

from .client import TASK_TERMINAL_STATUSES, OpenIClient, dump, legacy_task_id, numeric_task_id
from .v4 import _message

__all__ = ["openi_task_wait", "openi_task_monitor", "openi_task_diagnose", "openi_task_batch"]

_TERMINAL = TASK_TERMINAL_STATUSES | {"CANCELED", "COMPLETED", "ERROR", "TIMEOUT"}
_SUCCESS = {"SUCCEEDED", "COMPLETED", "FINISHED"}


def _summary(detail: dict) -> dict:
    if not isinstance(detail, dict) or not isinstance(detail.get("task", detail), dict):
        raise ValueError("任务详情无效")
    task = {**detail, **detail.get("task", {})}
    status = next((task.get(k) for k in ("phase", "status", "Status", "task_status", "TaskStatus")
                   if isinstance(task.get(k), str) and task[k].strip()), None)
    if not status:
        raise ValueError("未返回有效的任务阶段")
    fields = ("display_job_name", "job_type", "compute_source", "formatted_duration",
              "failed_reason", "phase_description", "stop_source", "repo_full_name")
    return {"status": status.strip().upper(), **{k: task[k] for k in fields if task.get(k)}}


def openi_task_wait(
    task_id: str | int, until: str = "RUNNING", timeout: float = 300, interval: float = 5,
) -> str:
    """等待指定状态或任意终态 TERMINAL。timeout=0 只查一次，超时不会停止任务。

    ok 表示达到等待目标。等待任意终态时，另看 task_succeeded 判断任务是否成功。
    """
    identity = legacy_task_id(task_id)
    target = until.strip().upper()
    if not target or not 0 <= timeout <= 86400 or not math.isfinite(interval) or interval <= 0:
        raise ValueError("须指定目标状态、0 到 86400 秒的超时和正的轮询间隔")
    start = time.monotonic()
    deadline = start + timeout
    polls = 0
    with OpenIClient() as client:
        while True:
            polls += 1
            status = _summary(client.task_brief(identity))["status"]
            terminal = status in _TERMINAL
            reached = terminal if target == "TERMINAL" else status == target
            remaining = deadline - time.monotonic()
            if reached or terminal or remaining <= 0:
                break
            time.sleep(min(remaining, max(0.1, interval)))
    report = {
        "ok": reached, "task_id": identity, "until": target, "status": status,
        "terminal": terminal, "task_succeeded": status in _SUCCESS if terminal else None,
        "timed_out": not reached and not terminal, "polls": polls,
        "elapsed_seconds": round(time.monotonic() - start, 3),
    }
    if not reached:
        report["error"] = "任务已进入其他终态" if terminal else "等待超时，未对任务执行操作"
    return dump(report)


def _redact(value: Any, token: str | None) -> Any:
    # Redact individual strings. A URL in serialized JSON may touch a quote or comma.
    if isinstance(value, str):
        return _message(value, token)
    if isinstance(value, dict):
        return {k: _redact(v, token) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v, token) for v in value]
    return value


def _bounded(value: Any, token: str | None) -> Any:
    """Bound each independent snapshot section and redact signed links before clipping."""
    safe = _redact(value, token)
    text = json.dumps(safe, ensure_ascii=False, default=str)
    if len(text) > 16384:
        return {"truncated": True, "excerpt": text[:8192] + "\n…\n" + text[-8192:]}
    return safe


def _bounded_result(result: Any, token: str | None) -> dict:
    """Clip oversized receipt fields individually so ok, status and IDs survive."""
    if not isinstance(result, dict):
        return {"ok": False, "response": _bounded(result, token)}
    return {key: _bounded(value, token) for key, value in result.items()}


def _snapshot(task_id: str | int, lines: int) -> dict:
    if not 1 <= lines <= 1000:
        raise ValueError("lines 须在 1 到 1000 之间")
    identity = legacy_task_id(task_id)
    report: dict[str, Any] = {"task_id": identity}
    errors = {}
    with OpenIClient() as client:
        readers = {
            "task": lambda: _summary(client.task(identity)),
            "logs": lambda: client.task_log(identity, lines=lines),
            "resources": lambda: client.task_resource_usage(identity),
            "loss": lambda: client.task_loss(identity),
            "events": lambda: client.task_operation_profile(identity),
        }
        for key, read in readers.items():
            try:
                report[key] = _bounded(read(), client.creds.token)
            except Exception as exc:
                # Logs and metrics often become available at different times.
                errors[key] = _message(str(exc), client.creds.token)[:300] or type(exc).__name__
    report.update(ok="task" in report, partial=bool(errors) and len(errors) < len(readers), errors=errors)
    if "task" in errors:
        report["error"] = errors["task"]
    return report


def openi_task_monitor(task_id: str | int, lines: int = 50) -> str:
    """获取当前状态、近期日志、资源用量、loss 和事件的快照。partial 和 errors 标出不可用项。"""
    return dump(_snapshot(task_id, lines))


_RULES = (
    (r"out of memory|oomkilled|\bOOM\b|显存不足|内存不足", "内存或显存不足", "核对峰值用量，降低批次大小或选择更大规格"),
    (r"ModuleNotFoundError|ImportError|No module named", "依赖导入失败", "核对镜像里的 Python 环境、依赖版本和模块路径"),
    (r"FileNotFoundError|No such file or directory|文件不存在", "文件路径无效", "核对代码分支、启动文件和数据挂载目录"),
    (r"ImagePullBackOff|ErrImagePull|failed to pull image|拉取镜像失败", "镜像拉取失败", "检查镜像地址、访问权限和规格兼容性"),
    (r"FailedScheduling|unschedulable|insufficient (?:cpu|memory|gpu)|资源不足", "调度资源不足", "查看节点事件和可用队列，核对卡数及节点数"),
    (r"No space left on device|disk quota exceeded", "存储空间不足", "检查任务磁盘和挂载目录的配额"),
)


def openi_task_diagnose(task_id: str | int, lines: int = 100) -> str:
    """从失败原因、近期日志和调度事件匹配可能原因。返回命中证据和建议，不自动重试。"""
    report = _snapshot(task_id, lines)
    findings = []
    task = report.get("task", {})
    evidence = {"reason": [task.get(k) for k in ("failed_reason", "phase_description", "stop_source")],
                "events": report.get("events"), "logs": report.get("logs")}
    for pattern, cause, suggestion in _RULES:
        for source, value in evidence.items():
            match = re.search(pattern, str(value), flags=re.IGNORECASE)
            if match:
                findings.append({"cause": cause, "source": source, "matched": match.group(),
                                 "suggestion": suggestion})
                break
    if not findings:
        report["note"] = "未匹配到明确原因，请结合任务阶段、事件和完整日志检查。"
    return dump({**report, "findings": findings})


def openi_task_batch(
    task_ids: list[str | int], action: str = "query", confirm: StrictBool = False,
    wait_seconds: float = 30,
) -> str:
    """按输入顺序处理 1 到 50 个任务。query 查询，stop/restart/delete 默认只预览。

    confirm=true 后逐项执行并回读，重启可能计费，删除不可恢复。单项失败不会重试或中断后续项。
    """
    if action not in ("query", "stop", "restart", "delete"):
        raise ValueError("action 须为 query、stop、restart 或 delete")
    if not 1 <= len(task_ids) <= 50 or not 0 <= wait_seconds <= 3600:
        raise ValueError("批次须包含 1 到 50 个任务，单项确认时间须在 0 到 3600 秒之间")
    # Canonicalize before any write. "007", "7" and 7 refer to the same task.
    ids = list(dict.fromkeys(str(numeric_task_id(value)) for value in task_ids))
    report = {"action": action, "task_ids": ids, "count": len(ids)}
    if action != "query" and confirm is not True:
        return dump({**report, "ok": True, "dry_run": True, "requires_confirmation": True})
    results = []
    with OpenIClient() as client:
        for identity in ids:
            try:
                if action == "query":
                    result = {"ok": True, **_summary(client.task(identity))}
                else:
                    result = client.task_action_verified(
                        "del" if action == "delete" else action, identity, wait_seconds=wait_seconds,
                    )
                results.append({**_bounded_result(result, client.creds.token), "task_id": identity})
            except Exception as exc:
                results.append({"ok": False, "task_id": identity,
                                "error": _message(str(exc), client.creds.token)[:300]})
    failed = sum(item.get("ok") is not True for item in results)
    return dump({**report, "ok": failed == 0, "dry_run": False, "results": results,
                 "succeeded": len(ids) - failed, "failed": failed})
