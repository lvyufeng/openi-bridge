"""Token resolution, mirroring the official openi CLI precedence rules."""

from __future__ import annotations

import functools
import inspect
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

DEFAULT_ENDPOINT = "https://openi.pcl.ac.cn"


def token_file() -> Path:
    """令牌文件的位置，每次都按当前的 HOME 算。

    不要把它缓存成模块级常量：那样 ``HOME`` 变了（测试隔离、或用户在同一个
    进程里切配置）也还读旧路径，而读的是哪个令牌文件是这里最要紧的事情。
    """
    return Path.home() / ".openi" / "token.json"


# 兼容旧引用；真正读取请用 token_file()，它按当前 HOME 重新计算。
TOKEN_FILE = token_file()


@dataclass(frozen=True)
class Credentials:
    endpoint: str
    token: Optional[str]

    @property
    def has_token(self) -> bool:
        return bool(self.token)


def _read_token_file() -> dict:
    try:
        data = json.loads(token_file().read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


_selected: ContextVar[Credentials | None] = ContextVar("selected_account", default=None)


@contextmanager
def account_scope(whoami: str | int | None) -> Iterator[None]:
    """Pin a saved account for this call, including task cleanup and lease lookup."""
    if whoami is None:
        yield
        return

    # Keep the CLI's account ordering, including its legacy top-level token.
    from openi.core.auth import choose_account, stored_accounts
    from openi.core.errors import OpeniError

    accounts, _ = stored_accounts(_read_token_file())
    try:
        record = choose_account(accounts, whoami)
    except OpeniError as exc:
        raise ValueError(str(exc)) from None
    creds = Credentials(endpoint=record["endpoint"].rstrip("/"), token=record["token"])
    reset = _selected.set(creds)
    try:
        yield
    finally:
        _selected.reset(reset)


def account_tool(fn: Callable[..., str]) -> Callable[..., str]:
    """Expose a keyword-only account selector in the schema of a synchronous tool."""
    @functools.wraps(fn)
    def scoped(*args: Any, whoami: str | int | None = None, **kwargs: Any) -> str:
        with account_scope(whoami):
            return fn(*args, **kwargs)

    sig = inspect.signature(fn, eval_str=True)
    selector = inspect.Parameter(
        "whoami", inspect.Parameter.KEYWORD_ONLY, annotation=str | int | None, default=None
    )
    scoped.__signature__ = sig.replace(parameters=[*sig.parameters.values(), selector])
    return scoped


def resolve_credentials(
    token: Optional[str] = None, endpoint: Optional[str] = None
) -> Credentials:
    """Resolve credentials with the same precedence as the official CLI.

    Explicit arguments win, then ~/.openi/token.json, then the environment.
    """
    selected = _selected.get()
    if selected is not None and token is None and endpoint is None:
        return selected
    saved = _read_token_file()
    resolved_token = token or saved.get("token") or os.getenv("OPENI_TOKEN") or None
    resolved_endpoint = (
        endpoint
        or saved.get("endpoint")
        or os.getenv("OPENI_ENDPOINT")
        or DEFAULT_ENDPOINT
    )
    return Credentials(endpoint=resolved_endpoint.rstrip("/"), token=resolved_token)

