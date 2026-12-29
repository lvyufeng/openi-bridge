"""Read-only planning and opt-in recreation of an OpenI 4 task."""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from . import v4
from .client import OpenIClient, OpenIError, dump, legacy_task_id

__all__ = ["openi_task_preflight", "openi_task_clone"]


class _Plan(BaseModel):
    """Only these creation fields may be copied or overridden."""

    model_config = ConfigDict(extra="forbid", strict=True)
    job_type: str
    compute_source: str
    spec_id: int
    image_id: str | None = None
    external_image_url: str | None = None
    repo_full_name: str | None = None
    repo_branch_name: str | None = None
    repo_commit_id: str | None = None
    repo_boot_file: str | None = None
    repo_boot_file_args: list[str] | None = None
    datasets: list[str] | None = None
    models: list[str] | None = None
    display_job_name: str | None = None
    description: str | None = None
    internet_required: bool = False
    work_server_number: int | None = None
    time_limit_hours: int | None = None
    service_endpoint: str | None = None
    port: int | None = None

    def check(self) -> None:
        if self.job_type not in ("TRAIN", "DEBUG", "ONLINEINFERENCE"):
            raise ValueError("仅支持 DEBUG、TRAIN、ONLINEINFERENCE")
        if not self.compute_source.strip() or self.spec_id < 1:
            raise ValueError("须指定有效的 compute_source 和 spec_id")
        if (self.image_id is None) == (self.external_image_url is None) or not (
            self.image_id or self.external_image_url or ""
        ).strip():
            raise ValueError("请提供 image_id 或 external_image_url，二选一")
        if self.repo_full_name is None and (self.job_type != "DEBUG" or self.repo_branch_name or self.repo_commit_id):
            raise ValueError("训练、在线推理或指定分支及提交时须提供 repo_full_name")
        if any(ref is not None and not ref.strip() for ref in (self.repo_branch_name, self.repo_commit_id)):
            raise ValueError("指定的分支或提交不能为空")
        if self.repo_boot_file and ("\\" in self.repo_boot_file or
                                   any(p in ("", ".", "..") for p in self.repo_boot_file.split("/"))):
            raise ValueError("启动文件须为仓库内的相对路径")
        subjects = [*(self.datasets or []), *(self.models or [])]
        if self.repo_full_name is not None:
            subjects.append(self.repo_full_name)
        if any(not re.fullmatch(r"[^/\s]+/[^/\s]+", name) for name in subjects):
            raise ValueError("代码仓、数据集和模型均须填写 owner/name")
        if self.job_type == "DEBUG":
            if self.repo_boot_file is not None:
                raise ValueError("DEBUG 不接受启动文件")
            if self.time_limit_hours is not None and not -1 <= self.time_limit_hours <= 24:
                raise ValueError("调试时限须在 -1 到 24 小时之间")
        elif not (self.repo_boot_file or "").endswith(".py") or self.time_limit_hours is not None:
            raise ValueError("非调试任务须提供 .py 启动文件，且不支持 time_limit_hours")
        if self.job_type != "TRAIN" and (self.work_server_number is not None or self.repo_boot_file_args):
            raise ValueError("仅 TRAIN 支持节点数量和启动参数")
        if self.work_server_number is not None and self.work_server_number <= 0:
            raise ValueError("节点数须为正整数")
        for arg in self.repo_boot_file_args or []:
            key, equal, _ = arg.partition("=")
            if not equal or not key.strip():
                raise ValueError("启动参数须使用 KEY=VALUE 格式")
        if self.port is not None or self.service_endpoint is not None:
            if (self.job_type != "ONLINEINFERENCE" or not re.fullmatch(r"[a-z][a-z0-9]+", self.service_endpoint or "")
                    or not 8000 <= (self.port or 0) <= 8800):
                raise ValueError("在线推理需要同时指定有效的 service_endpoint 和 8000 到 8800 的端口")


def _fetch(method, **params) -> dict:
    result = json.loads(v4.invoke(method, **params))
    if not result.get("ok") or not isinstance(result.get("data"), dict):
        raise ValueError(result.get("error") or "平台返回的检查结果无效")
    return result["data"]


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"未获得有效的{label}，无法确认预算")
    return value


def hourly_points(price: float, cards: int, nodes: int = 1) -> Decimal:
    """Compute a whole job's rate without rounding per-card fractions."""
    if type(cards) is not int or cards < 0:
        raise ValueError("无法确认规格卡数")
    return Decimal(str(_number(price, "单价"))) * max(1, cards) * nodes


def _check_repository(plan: _Plan, checks: dict) -> None:
    import openi

    name = plan.repo_full_name
    if not name:
        return
    branch = plan.repo_branch_name
    repo = _fetch(openi.repo.info, full_name=name, branches=bool(branch))
    if not repo.get("repository") or (branch and branch not in repo.get("branches", [])):
        raise ValueError("代码仓或分支不可用")
    checks["repo"] = name
    if not (plan.repo_commit_id or plan.repo_boot_file):
        return
    ref = plan.repo_commit_id or branch or repo["repository"].get("default_branch")
    try:
        with OpenIClient() as client:
            if plan.repo_commit_id:
                commits = client.repo_commits(name, ref=ref, limit=1)
                sha = commits[0].get("sha") if commits else None
                if not sha or not sha.lower().startswith(plan.repo_commit_id.lower()):
                    raise ValueError("未找到指定提交")
                ref = sha
            checks["repo_ref"] = ref or "HEAD"
            if plan.repo_boot_file:
                directory, _, filename = plan.repo_boot_file.rpartition("/")
                # Read the directory, never the contents of the user's script.
                entries = client.repo_contents(name, ref=ref, path=quote(directory))
                if not isinstance(entries, list) or not any(
                    isinstance(row, dict) and row.get("type") == "file" and row.get("name") == filename
                    for row in entries
                ):
                    raise ValueError("指定版本的仓库中未找到启动文件")
                checks["repo_boot_file"] = plan.repo_boot_file
    except OpenIError as exc:
        raise ValueError("无法确认仓库提交或启动文件，请检查版本、路径和读取权限") from exc


def openi_task_preflight(
    job_type: str, compute_source: str, spec_id: int,
    image_id: str | None = None, external_image_url: str | None = None,
    repo_full_name: str | None = None, repo_boot_file: str | None = None,
    repo_branch_name: str | None = None, datasets: list[str] | None = None,
    models: list[str] | None = None, work_server_number: int | None = None,
    internet_required: bool = False, hours: float = 1, budget: float | None = None,
    repo_commit_id: str | None = None, repo_boot_file_args: list[str] | None = None,
    display_job_name: str | None = None, description: str | None = None,
    time_limit_hours: int | None = None, service_endpoint: str | None = None,
    port: int | None = None, idempotency_key: str | None = None,
) -> str:
    """只读核对创建参数、启动文件、规格、镜像、挂载和预计积分。外部镜像只检查规格支持。

    hours 为预计时长，budget 为积分上限。不会预留资源、拉镜像或执行启动脚本。
    """
    params = locals()
    import openi

    if idempotency_key is not None and not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", idempotency_key):
        raise ValueError("幂等键须为 8 到 128 个字母、数字、下划线或连字符")
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError("预计时长须为正数")
    if budget is not None:
        _number(budget, "预算")
    plan = _Plan.model_validate({key: params[key] for key in _Plan.model_fields})
    plan.check()
    checks: dict[str, Any] = {}
    try:
        data = _fetch(openi.task.specs, job_type=job_type, compute_source=compute_source,
                      image_id=image_id, external_image=external_image_url is not None,
                      work_server_number=work_server_number, internet_required=internet_required)
        spec = next((s for s in data.get("specs", []) if str(s.get("spec_id")) == str(spec_id)
                     and s.get("job_type", job_type) == job_type
                     and s.get("compute_source", compute_source) == compute_source), None)
        if not spec or (external_image_url and spec.get("external_image_supported") is False):
            raise ValueError("没有与任务、镜像及资源条件匹配的规格")
        nodes = work_server_number or 1
        if spec.get("allowed_work_server_numbers") and nodes not in spec["allowed_work_server_numbers"]:
            raise ValueError("该规格不支持所选节点数")
        checks["spec_id"] = spec_id
        _check_repository(plan, checks)
        for kind, names, api in (("datasets", datasets, openi.dataset), ("models", models, openi.model)):
            checks[kind] = []
            for name in dict.fromkeys(names or []):
                resource = _fetch(api.info, full_name_or_id=name)
                if not resource or resource.get("is_delete") or not (resource.get("id") or resource.get("uuid")):
                    raise ValueError(f"未确认挂载资源可用 {name}")
                checks[kind].append(name)
        price = _number((spec.get("price") or {}).get("unit_price"), "单价")
        cards = _number(spec.get("acc_cards_num"), "卡数")
        if cards == 0 and compute_source.upper() != "CPU":
            raise ValueError("无法确认加速卡数量")
        balance = _number(_fetch(openi.task.balance).get("balance"), "积分余额")
        rate = hourly_points(price, cards, nodes)
        cost = rate * Decimal(str(hours))
        checks.update(balance=balance, hours=hours, unit_price=price, cards_per_node=cards,
                      nodes=nodes, price_per_hour=float(rate), estimated_points=float(cost), budget=budget)
        if cost > Decimal(str(balance)):
            raise ValueError("预计消耗超过积分余额")
        if budget is not None and cost > Decimal(str(budget)):
            raise ValueError("预计消耗超过指定预算")
    except ValueError as exc:
        return dump({"ok": False, "checks": checks, "error": str(exc)})
    return dump({"ok": True, "checks": checks})


def _mounts(items: list, field: str) -> list[str]:
    names = []
    for item in items:
        if isinstance(item, dict):
            if item.get("is_delete"):
                raise ValueError("来源任务含已删除挂载，请显式覆盖挂载列表")
            name = item.get("full_name") or item.get(field) or item.get("name")
            if name and "/" not in name and item.get("owner_name"):
                name = f"{item['owner_name']}/{name}"
        else:
            name = item
        if not isinstance(name, str) or "/" not in name:
            raise ValueError("无法还原挂载名称，请显式覆盖 datasets 或 models")
        names.append(name)
    return names


def _copy_plan(source: dict, overrides: dict) -> _Plan:
    task = source.get("task", source)
    if not isinstance(task, dict):
        raise ValueError("无法读取原任务的配置")
    # A new job gets a fresh identity, display name and idempotency key.
    values = {k: task[k] for k in _Plan.model_fields
              if k != "display_job_name" and task.get(k) not in (None, "")}
    spec = task.get("spec") or {}
    values.setdefault("spec_id", spec.get("spec_id") or spec.get("id"))
    if "image_id" in overrides:
        values.pop("external_image_url", None)
    if "external_image_url" in overrides:
        values.pop("image_id", None)
    if "repo_full_name" in overrides and overrides["repo_full_name"] != task.get("repo_full_name"):
        values.pop("repo_branch_name", None)
        values.pop("repo_commit_id", None)
    if "repo_branch_name" in overrides:
        values.pop("repo_commit_id", None)
    for key, field, name in (("datasets", "dataset_list", "dataset_name"),
                             ("models", "pretrain_model_list", "name")):
        if key not in overrides and field in task:
            values[key] = _mounts(task[field] or [], name)
    kind = overrides.get("job_type", task.get("job_type"))
    if kind == "TRAIN" and "repo_boot_file_args" not in overrides:
        args = []
        for arg in task.get("repo_boot_file_args") or []:
            if isinstance(arg, dict):
                if not arg.get("label") or "value" not in arg:
                    raise ValueError("无法还原启动参数，请指定 repo_boot_file_args")
                arg = f"{arg['label']}={arg['value']}"
            args.append(arg)
        values["repo_boot_file_args"] = args
    if kind == "ONLINEINFERENCE" and task.get("endpoint"):
        values["service_endpoint"] = task["endpoint"]
    for key, allowed in (("repo_boot_file_args", "TRAIN"), ("work_server_number", "TRAIN"),
                         ("time_limit_hours", "DEBUG"), ("port", "ONLINEINFERENCE"),
                         ("service_endpoint", "ONLINEINFERENCE")):
        if kind != allowed:
            values.pop(key, None)
    if kind == "DEBUG":
        values.pop("repo_boot_file", None)
    try:
        plan = _Plan.model_validate({**values, **overrides})
    except ValidationError as exc:
        fields = ", ".join(str(err["loc"][0]) for err in exc.errors(include_input=False))
        raise ValueError(f"请补齐或修正创建字段 {fields}") from None
    plan.check()
    return plan


def openi_task_clone(
    task_id: str | int, overrides: dict[str, Any] | None = None,
    confirm: StrictBool = False, idempotency_key: str | None = None,
) -> str:
    """预览现有任务配置，可用 overrides 覆盖 openi_task_create 的字段。

    不继承任务名和幂等键。confirm=true 创建新计费任务，建议显式提供新的幂等键。
    """
    identity = legacy_task_id(task_id)
    with OpenIClient() as client:
        source = client.task(identity)
    if not isinstance(source, dict):
        raise ValueError("来源任务详情无效")
    plan = _copy_plan(source, overrides or {})
    if confirm is not True:
        return dump({"ok": True, "dry_run": True, "source_task_id": identity,
                     "params": plan.model_dump(exclude_none=True)})
    return v4.invoke("task_create", **plan.model_dump(), idempotency_key=idempotency_key)
