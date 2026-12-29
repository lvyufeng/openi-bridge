"""Explicit, typed adapters for OpenI 4's discovery and resource APIs."""

from __future__ import annotations

from pathlib import Path

from .v4 import invoke

__all__ = [
    "openi_task_types", "openi_task_specs", "openi_task_balance", "openi_org_list",
    "openi_repo_list", "openi_repo_info", "openi_repo_create",
    "openi_dataset_list", "openi_dataset_info", "openi_dataset_create",
    "openi_dataset_upload", "openi_dataset_download",
    "openi_model_list", "openi_model_info", "openi_model_create",
    "openi_model_upload", "openi_model_download",
]


def _sdk():
    import openi

    return openi


def openi_task_types(job_type: str | None = None) -> str:
    """查询平台支持的任务类型及算力来源，可指定 job_type。"""
    return invoke(_sdk().task.types, job_type=job_type)


def openi_task_specs(
    job_type: str | None = None, compute_source: str | None = None,
    image_id: str | None = None, external_image: bool = False,
    internet_required: bool = False, visualize_required: bool = False,
    work_server_number: int | None = None,
) -> str:
    """按任务、算力、镜像、联网、可视化和节点数查询规格。image_id 和 external_image 互斥。"""
    return invoke(_sdk().task.specs, **locals())


def openi_task_balance() -> str:
    """查看当前账号的积分余额、累计获得与累计消耗。"""
    return invoke(_sdk().task.balance)


def openi_org_list(can_create: str | None = None) -> str:
    """列出组织。传 repo、dataset 或 model 筛选有对应创建权限的组织。"""
    if can_create not in (None, "repo", "dataset", "model"):
        raise ValueError("can_create 须为 repo、dataset 或 model")
    return invoke(_sdk().org.list, can_create=can_create)


def openi_repo_list(
    query: str = "", visibility: str = "all", owner_name: str | None = None,
    page: int = 1, page_size: int = 12,
) -> str:
    """分页检索可访问的仓库，支持 owner_name 和 visibility（all/public/private）。"""
    return invoke(_sdk().repo.list, **locals())


def openi_repo_info(full_name: str, branches: bool = False) -> str:
    """按 owner/name 查仓库，branches=true 同时返回分支及其提交。"""
    return invoke(_sdk().repo.info, **locals())


def openi_repo_create(
    name: str, alias: str | None = None, org: str | None = None,
    description: str | None = None, private: bool = False, auto_init: bool = False,
    default_branch: str | None = None, readme: str | None = None,
    gitignores: str | None = None, license: str | None = None,
) -> str:
    """创建个人或组织代码仓，默认公开且不初始化。传 org 指定组织登录名。"""
    return invoke(_sdk().repo.create, **locals())


def openi_dataset_list(
    query: str = "", visibility: str = "all", owner_name: str | None = None,
    creator_name: str | None = None, owner_type: str | None = None,
    page: int = 1, page_size: int = 12, order_by: str | None = None,
    recommend: bool = False, tags: list[str] | None = None, tasks: list[str] | None = None,
    licenses: str | None = None,
) -> str:
    """检索可访问的数据集。支持公开性、个人或组织归属、创建者、类别、任务和许可筛选。"""
    tags, tasks = tags or [], tasks or []
    return invoke(_sdk().dataset.list, **locals())


def openi_model_list(
    query: str = "", visibility: str = "all", owner_name: str | None = None,
    creator_name: str | None = None, owner_type: str | None = None,
    page: int = 1, page_size: int = 12, order_by: str | None = None,
    recommend: bool = False, label: str | None = None,
    engine: str | None = None, model_type: str | None = None,
) -> str:
    """检索可访问的模型。支持可见性、归属、创建者、标签、模型类型和引擎（如 pytorch）。"""
    return invoke(_sdk().model.list, **locals())


def openi_dataset_info(full_name_or_id: str, include_readme: bool = False) -> str:
    """用 owner/name 或 UUID 查数据集，可附带 README。"""
    return invoke(_sdk().dataset.info, **locals())


def openi_model_info(full_name_or_id: str, include_readme: bool = False) -> str:
    """用 owner/name 或 UUID 查模型，可附带 README。"""
    return invoke(_sdk().model.info, **locals())


def openi_dataset_create(
    name: str, alias: str | None = None, org: str | None = None, private: bool = False,
    license: str | None = None, tags: list[str] | None = None, tasks: list[str] | None = None,
) -> str:
    """在当前账号或组织 org 下创建空数据集。默认公开，私有资源请传 private=true。"""
    tags, tasks = tags or [], tasks or []
    return invoke(_sdk().dataset.create, **locals())


def openi_model_create(
    name: str, alias: str | None = None, org: str | None = None, private: bool = False,
    license: str | None = None, engine: str = "pytorch", labels: list[str] | None = None,
) -> str:
    """在当前账号或组织 org 下创建空模型库，默认公开，engine 填框架名。"""
    return invoke(_sdk().model.create, **locals())


def _paths(value: str | list[str], max_workers: int) -> list[str]:
    if not 1 <= max_workers <= 100:
        raise ValueError("max_workers 须在 1 到 100 之间")
    # The SDK interprets an empty selection as a request for the entire repository.
    paths = [p.strip() for p in value.split(",")] if isinstance(value, str) else value
    if not paths or any(not p.strip() for p in paths):
        raise ValueError("文件列表和每个路径必须非空")
    return paths


def _upload(method, full_name_or_id, file_or_folder_path, upload_name, max_workers) -> str:
    paths = _paths(file_or_folder_path, max_workers)
    if upload_name is not None and (
        not upload_name.strip() or len(paths) != 1 or Path(paths[0]).is_dir()
    ):
        raise ValueError("upload_name 只用于重命名单个文件")
    return invoke(method, full_name_or_id=full_name_or_id, file_or_folder_path=paths,
                  upload_name=upload_name, max_workers=max_workers)


def _download(method, full_name_or_id, filename, local_dir, force, max_workers) -> str:
    if filename is not None:
        filename = _paths(filename, max_workers)
    elif not 1 <= max_workers <= 100:
        raise ValueError("max_workers 须在 1 到 100 之间")
    return invoke(method, full_name_or_id=full_name_or_id, filename=filename,
                  local_dir=local_dir, force=force, max_workers=max_workers)


def openi_dataset_upload(
    full_name_or_id: str, file_or_folder_path: str | list[str],
    upload_name: str | None = None, max_workers: int = 4,
) -> str:
    """并发上传数据集文件或目录，可用 upload_name 重命名单个文件。"""
    return _upload(_sdk().dataset.upload, **locals())


def openi_model_upload(
    full_name_or_id: str, file_or_folder_path: str | list[str],
    upload_name: str | None = None, max_workers: int = 4,
) -> str:
    """并发上传模型文件或目录，可用 upload_name 重命名单个文件。"""
    return _upload(_sdk().model.upload, **locals())


def openi_dataset_download(
    full_name_or_id: str, filename: str | list[str] | None = None,
    local_dir: str | None = None, force: bool = False, max_workers: int = 4,
) -> str:
    """下载到服务进程所在机器。filename 可选多个文件，省略将下载全部数据集文件。"""
    return _download(_sdk().dataset.download, **locals())


def openi_model_download(
    full_name_or_id: str, filename: str | list[str] | None = None,
    local_dir: str | None = None, force: bool = False, max_workers: int = 4,
) -> str:
    """下载到服务进程所在机器。filename 可选多个文件，省略将下载全部模型文件。"""
    return _download(_sdk().model.download, **locals())
