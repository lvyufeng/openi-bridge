"""Python execution and Notebook operations on an existing OpenI task."""

from __future__ import annotations

from .client import numeric_task_id
from .v4 import invoke

__all__ = [
    "openi_task_remote_exec", "openi_notebook_list", "openi_notebook_info",
    "openi_notebook_upload", "openi_notebook_download", "openi_notebook_run",
]


def _execute(params: dict, action: str | None = None) -> str:
    import openi

    params["task_id"] = numeric_task_id(params["task_id"])
    for key in ("timeout", "ready_timeout"):
        if key in params and not 0 < params[key] <= 86400:
            raise ValueError(f"{key} 须大于 0 且不超过 86400 秒")
    if not 1 <= params.get("output_limit", 1) <= 16 * 1024 * 1024:
        raise ValueError("output_limit 须为 1 到 16777216 之间的字节数")
    if params.get("cell") is not None and params.get("through") is not None:
        raise ValueError("cell 与 through 只能指定一个")
    for key in ("cell", "through"):
        if params.get(key) is not None and params[key] < 1:
            raise ValueError("单元编号从 1 开始")
    if action is not None:
        return invoke(openi.notebook, action=action, **params)
    return invoke(openi.run_remote, **params)


def openi_task_remote_exec(
    task_id: int | str, path: str | None = None, local: str | None = None,
    code: str | None = None, kernel_id: str | None = None, cwd: str | None = None,
    cell: int | None = None, through: int | None = None, overwrite: bool = False,
    timeout: float = 300, ready_timeout: float = 30, output_limit: int = 1048576,
) -> str:
    """在现有任务上执行远程 .py、服务端本地文件 local 或代码 code，三选一。

    local 可以是 .py 或 .ipynb，后者会在本地生成 .executed.ipynb。
    云端 Notebook 请用 openi_notebook_run。仅代码片段或 Notebook 可复用 kernel_id。
    """
    if sum(v is not None for v in (path, local, code)) != 1:
        raise ValueError("path、local、code 必须且只能指定一个")
    # run_remote automatically writes a remote notebook back to its source.
    if path is not None and not path.lower().endswith(".py"):
        raise ValueError("path 只接受 .py，远程 Notebook 请用 openi_notebook_run")
    return _execute(locals())


def openi_notebook_list(task_id: int | str, path: str = "", ready_timeout: float = 30) -> str:
    """列出任务中相对 Jupyter 根目录的 Notebook 和子目录。"""
    return _execute(locals(), "list")


def openi_notebook_info(
    task_id: int | str, path: str, cell: int | None = None, ready_timeout: float = 30,
) -> str:
    """查看远程 .ipynb 的单元内容。可用从 1 开始的 cell 指定一个单元。"""
    return _execute(locals(), "info")


def openi_notebook_upload(
    task_id: int | str, local_file: str, path: str,
    overwrite: bool = False, ready_timeout: float = 30,
) -> str:
    """上传 local_file 到任务下的 .ipynb 路径 path，默认不覆盖。"""
    return _execute(locals(), "upload")


def openi_notebook_download(
    task_id: int | str, path: str, output: str,
    overwrite: bool = False, ready_timeout: float = 30,
) -> str:
    """下载任务中的 Notebook 到本地 .ipynb 文件 output，默认不覆盖。"""
    return _execute(locals(), "download")


def openi_notebook_run(
    task_id: int | str, path: str, cell: int | None = None, through: int | None = None,
    cwd: str | None = None, output: str | None = None, save_remote: bool = False,
    overwrite: bool = False, timeout: float = 300, ready_timeout: float = 30,
    output_limit: int = 1048576,
) -> str:
    """在任务中运行整个 Notebook、指定 cell 或截至 through 的单元（从 1 开始）。

    output 可选本地结果路径，overwrite 仅控制本地覆盖。save_remote=true 会回写远端文件。
    """
    return _execute(locals(), "run")
