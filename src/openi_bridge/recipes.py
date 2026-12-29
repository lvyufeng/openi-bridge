"""YAML task recipes: preview or idempotently create a small batch of tasks."""

from __future__ import annotations

import hashlib
import itertools
import json
from typing import Any

from pydantic import StrictBool, ValidationError

from . import v4
from .client import dump
from .planning import _Plan

__all__ = ["openi_task_recipe"]

_MAX_BYTES = 64 * 1024
_MAX_ROWS = 20


def _load_yaml(yaml_text: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise ValueError("任务计划需要安装 PyYAML") from exc

    from yaml.constructor import ConstructorError
    from yaml.events import AliasEvent
    from yaml.nodes import MappingNode

    class _RecipeLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(AliasEvent):
                raise ConstructorError(
                    None, None, "任务计划不允许使用 YAML 别名", self.peek_event().start_mark
                )
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            if not isinstance(node, MappingNode):
                raise ConstructorError(None, None, "YAML 映射格式无效", node.start_mark)
            seen: set[str] = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    raise ConstructorError(None, None, "任务计划不允许使用 YAML 合并键", key_node.start_mark)
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise ConstructorError(None, None, "YAML 映射的键须为字符串", key_node.start_mark)
                if key in seen:
                    raise ConstructorError(
                        None, None, f"任务计划包含重复键 {key}", key_node.start_mark
                    )
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        return yaml.load(yaml_text, Loader=_RecipeLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        line = getattr(mark, "line", None)
        where = f"第 {line + 1} 行 " if isinstance(line, int) else ""
        problem = getattr(exc, "problem", None) or type(exc).__name__
        raise ValueError(
            f"任务计划 YAML 无效: {where}{type(exc).__name__}: {problem}"
        ) from None
    except RecursionError:
        raise ValueError("任务计划 YAML 嵌套过深") from None


def _field_names(exc: ValidationError) -> str:
    names: list[str] = []
    for error in exc.errors(include_input=False):
        location = error.get("loc") or ()
        name = str(location[0]) if location else "参数"
        if name not in names:
            names.append(name)
    return ", ".join(names)


def _row_key(run_id: str, params: dict[str, Any]) -> str:
    material = json.dumps(
        {"run_id": run_id, "task": params}, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return f"recipe-{hashlib.sha256(material.encode('ascii')).hexdigest()}"


def _plans(document: Any) -> list[_Plan]:
    if not isinstance(document, dict):
        raise ValueError("任务计划须为包含 task 的 YAML 映射")
    unknown = sorted(set(document) - {"task", "matrix"})
    if unknown:
        raise ValueError(f"任务计划包含未知字段 {', '.join(unknown)}")
    task = document.get("task")
    if not isinstance(task, dict):
        raise ValueError("任务计划须包含 task 映射")
    matrix = document.get("matrix", {})
    if not isinstance(matrix, dict):
        raise ValueError("matrix 须为字段到取值列表的映射")

    axes: list[tuple[str, list[Any]]] = []
    total = 1
    for name, values in matrix.items():
        if name not in _Plan.model_fields:
            raise ValueError(f"matrix 包含不支持的创建字段 {name}")
        if not isinstance(values, list) or not values:
            raise ValueError(f"matrix 字段 {name} 须为非空取值列表")
        total *= len(values)
        if total > _MAX_ROWS:
            raise ValueError(f"任务计划最多允许 {_MAX_ROWS} 条")
        axes.append((name, values))

    plans: list[_Plan] = []
    combinations = itertools.product(*(values for _, values in axes)) if axes else [()]
    names = [name for name, _ in axes]
    seen: dict[str, int] = {}
    for index, combination in enumerate(combinations, start=1):
        values = {**task, **dict(zip(names, combination))}
        try:
            plan = _Plan.model_validate(values)
            plan.check()
        except ValidationError as exc:
            raise ValueError(f"第 {index} 条任务参数无效: {_field_names(exc)}") from None
        except ValueError as exc:
            raise ValueError(f"第 {index} 条任务参数无效: {exc}") from None
        material = json.dumps(
            plan.model_dump(), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )
        if material in seen:
            raise ValueError(
                f"任务计划展开后包含重复任务（第 {seen[material]} 条与第 {index} 条）"
            )
        seen[material] = index
        plans.append(plan)
    return plans


def openi_task_recipe(
    yaml_text: str, confirm: StrictBool = False, run_id: str | None = None
) -> str:
    """预览或按 YAML 任务计划批量创建任务。

    计划包含 task（创建参数）和可选的 matrix（字段到取值列表，取笛卡尔积，最多 20 条）。
    默认只预览；confirm=true 时必须提供 run_id，并按 run_id 与每行内容生成稳定幂等键。
    """
    if not isinstance(yaml_text, str):
        raise ValueError("任务计划须为 YAML 文本")
    try:
        size = len(yaml_text.encode("utf-8"))
    except UnicodeEncodeError:
        raise ValueError("任务计划文本编码无效") from None
    if size > _MAX_BYTES:
        raise ValueError(f"任务计划不能超过 {_MAX_BYTES // 1024} KiB")
    if type(confirm) is not bool:
        raise ValueError("confirm 须为布尔值")
    if run_id is not None:
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id 须为非空字符串")
        try:
            run_id.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("run_id 编码无效") from None
    if confirm is True and run_id is None:
        raise ValueError("确认创建任务必须提供 run_id")

    plans = _plans(_load_yaml(yaml_text))

    if confirm is not True:
        rows = []
        for index, plan in enumerate(plans):
            row: dict[str, Any] = {"index": index, "params": plan.model_dump(exclude_none=True)}
            if run_id is not None:
                row["idempotency_key"] = _row_key(run_id, plan.model_dump())
            rows.append(row)
        report: dict[str, Any] = {"ok": True, "dry_run": True, "count": len(rows), "rows": rows}
        if run_id is not None:
            report["run_id"] = run_id
        return dump(report)

    results: list[dict[str, Any]] = []
    for index, plan in enumerate(plans):
        params = plan.model_dump()
        key = _row_key(run_id, params)
        entry: dict[str, Any] = {
            "index": index,
            "idempotency_key": key,
            "params": plan.model_dump(exclude_none=True),
            "ok": False,
        }
        try:
            raw = v4.invoke("task_create", **params, idempotency_key=key)
            if isinstance(raw, str):
                envelope = json.loads(raw)
            elif isinstance(raw, dict):
                envelope = raw
            else:
                envelope = None
        except Exception as exc:  # One failed row must not stop the remaining rows.
            envelope = None
            entry["error"] = f"任务创建调用失败 ({type(exc).__name__})"
        if envelope is None:
            entry.setdefault("error", "任务创建回执无效")
        elif not isinstance(envelope, dict):
            entry["error"] = "任务创建回执无效"
        else:
            for name, value in envelope.items():
                if name not in ("index", "params", "idempotency_key", "ok", "error"):
                    entry[name] = value
            entry["ok"] = envelope.get("ok") is True
            if entry["ok"]:
                entry.pop("error", None)
            else:
                entry["error"] = str(envelope.get("error") or envelope.get("msg") or "任务创建失败")
        results.append(entry)

    failed = sum(1 for entry in results if not entry["ok"])
    report = {
        "ok": failed == 0,
        "dry_run": False,
        "run_id": run_id,
        "count": len(results),
        "succeeded": len(results) - failed,
        "failed": failed,
        "results": results,
    }
    if failed:
        report["error"] = f"{failed} 条任务创建失败"
    return dump(report)
