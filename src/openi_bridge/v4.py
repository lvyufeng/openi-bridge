"""OpenI 4.0.0 operations for existing runtimes and the global creation API."""

from __future__ import annotations

import asyncio
import functools
import re
from typing import Any, Callable
from uuid import uuid4

from .auth import account_tool, resolve_credentials
from .client import dump


def sdk_tool(fn: Callable[..., str]) -> Callable[..., Any]:
    """The synchronous SDK owns its event loop. Keep it off MCP's server loop."""
    scoped = fn if fn.__name__ == "openi_accounts" else account_tool(fn)

    @functools.wraps(scoped)
    async def run(*args: Any, **kwargs: Any) -> str:
        try:
            return await asyncio.to_thread(scoped, *args, **kwargs)
        except ValueError as exc:
            return dump({"ok": False, "error": _message(str(exc), None)})
        except ImportError:
            return dump({"ok": False, "error": "请安装项目依赖 openi==4.0.0"})
        except Exception as exc:
            return dump({"ok": False, "error": f"OpenI 调用失败 ({type(exc).__name__})"})
    return run


def _accounts(switch: str | int | None) -> dict[str, Any]:
    from openi import accounts

    user = accounts.whoami(switch=switch)
    # Never serialize the SDK's complete account or user objects.
    data = {key: user[key] for key in ("username", "endpoint", "verified") if key in user}
    if switch is None:
        data["accounts"] = [
            {key: row[key] for key in ("index", "username", "endpoint", "default") if key in row}
            for row in user.get("accounts", [])
        ]
    return {"code": 0, "data": data}


def _message(value: str, token: str | None) -> str:
    if token:
        value = value.replace(token, "[redacted]")
    # Jupyter errors may contain a signed endpoint or an embedded query token.
    value = re.sub(r"(?i)(?:https?|wss?)://[^\s]+[?][^\s]+", "[redacted URL]", value)
    return value.replace("openi login", "openi-bridge login")


def invoke(operation: str | Callable[..., Any], **params: Any) -> str:
    """Return the SDK business envelope plus the bridge's ok/error fields."""
    from openi import OpeniError, TransferError, image, remote_files, task

    if operation == "image_save" and params.pop("confirm_public", False) is not True:
        return dump({"ok": False, "error": "保存的镜像会公开，请确认环境不含私有内容后传 confirm_public=true。"})

    extra: dict[str, Any] = {}
    if operation == "task_create":
        for name in ("repo_boot_file_args", "datasets", "models"):
            if params[name] is None:
                params[name] = []
        if params["idempotency_key"] is None:
            params["idempotency_key"] = uuid4().hex
        # The SDK does not echo generated keys on success. Keep the same key even
        # when the response is lost, so a caller can retrieve it without a POST.
        extra["idempotency_key"] = params["idempotency_key"]
    elif operation == "task_create_retrieve":
        extra["idempotency_key"] = params["idempotency_key"]

    creds = resolve_credentials()
    try:
        if operation == "accounts":
            result = _accounts(**params)
        else:
            if not creds.has_token:
                return dump({"ok": False, "error": "NO_TOKEN: 请先运行 openi-bridge login", **extra})
            params.update(token=creds.token, endpoint=creds.endpoint)
            if callable(operation):
                result = operation(**params)
            elif operation in ("task_remote_upload", "task_remote_download"):
                result = remote_files(operation.removeprefix("task_remote_"), **params)
            else:
                kernel = task.remote.kernel
                method = {
                    "task_remote_shell": task.remote.shell,
                    "task_kernel_list": kernel.list,
                    "task_kernel_create": kernel.create,
                    "task_kernel_info": kernel.info,
                    "task_kernel_run": kernel.run,
                    "task_kernel_interrupt": kernel.interrupt,
                    "task_kernel_restart": kernel.restart,
                    "task_kernel_delete": kernel.delete,
                    "task_create": task.create,
                    "task_create_retrieve": task.create_retrieve,
                    "image_list": image.list,
                    "image_save": image.save,
                    "image_status": image.status,
                }[operation]
                result = method(**params)
    except OpeniError as exc:
        error = {"ok": False, "error": _message(str(exc), creds.token), "error_type": exc.error_type}
        for key in ("code", "http_status", "request_id", "retry_after"):
            if exc.result.get(key) is not None:
                error[key] = exc.result[key]
        if getattr(exc, "status_code", None) is not None:
            error["status_code"] = exc.status_code
        if isinstance(exc, TransferError) and isinstance(exc.result.get("data"), dict):
            data = exc.result["data"]
            error["data"] = {
                key: [_message(str(item), creds.token) for item in data[key]]
                for key in ("succeeded", "failed", "skipped", "paths")
                if isinstance(data.get(key), list)
            }
        return dump({**error, **extra})
    except Exception as exc:
        # Unknown transport errors can include request URLs and credentials.
        return dump({"ok": False, "error": f"OpenI SDK 调用失败 ({type(exc).__name__})", **extra})

    if not isinstance(result, dict) or type(result.get("code")) is not int:
        return dump({"ok": False, "error": "OpenI SDK 返回的业务回执无效", **extra})
    data = result.get("data")
    partial = isinstance(data, dict) and bool(data.get("failed"))
    ok = result["code"] == 0 and not partial
    if not ok:
        message = "部分文件传输失败" if partial else str(result.get("msg") or "操作失败")
        result["error"] = result["msg"] = _message(message, creds.token)
    return dump({**result, "ok": ok, **extra})
