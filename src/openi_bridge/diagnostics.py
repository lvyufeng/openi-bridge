"""Offline, read-only diagnostics for the local OpenI bridge installation."""

from __future__ import annotations

import asyncio
import json
import platform
from importlib import metadata, util
from typing import Any

try:
    from .client import dump
except Exception:  # Missing dependencies must not make diagnostics unusable.
    def dump(value: dict[str, Any]) -> str:
        return json.dumps(value, ensure_ascii=False, indent=2)

__all__ = ["openi_doctor"]

_DEPENDENCIES = (
    ("openi", "openi"),
    ("mcp", "mcp"),
    ("pydantic", "pydantic"),
    ("yaml", "PyYAML"),
    ("httpx", "httpx"),
    ("websocket", "websocket-client"),
    ("tomlkit", "tomlkit"),
)


def _version() -> str:
    try:
        from . import __version__
    except Exception:
        __version__ = None
    return __version__ if isinstance(__version__, str) and __version__ else "unknown"


def _dependency(module: str, package: str) -> tuple[bool, str | None]:
    try:
        spec = util.find_spec(module)
    except Exception:
        spec = None
    if spec is None:
        return False, None
    try:
        loaded = __import__(module)
    except Exception:
        return False, None
    for name in (package, module):
        try:
            return True, metadata.version(name)
        except Exception:
            pass
    value = getattr(loaded, "__version__", None)
    return True, value if isinstance(value, str) and value else None


def _account_configured() -> bool:
    try:
        from .auth import resolve_credentials

        credentials = resolve_credentials()
        if isinstance(credentials, dict):
            return bool(credentials.get("has_token") or credentials.get("token"))
        if hasattr(credentials, "has_token"):
            return bool(credentials.has_token)
        return bool(getattr(credentials, "token", None))
    except Exception:
        return False


def _local_tool_count() -> int:
    try:
        from . import server

        return len(asyncio.run(server.mcp.list_tools()))
    except Exception:
        return 0


def openi_doctor() -> str:
    """Check the local installation offline without revealing credentials."""
    dependencies: dict[str, bool] = {}
    versions: dict[str, str | None] = {}
    for module, package in _DEPENDENCIES:
        installed, version = _dependency(module, package)
        dependencies[module] = installed
        versions[module] = version
    configured = _account_configured()
    tool_count = _local_tool_count()
    return dump({
        "ok": all(dependencies.values()) and tool_count > 0,
        "version": _version(),
        "python": platform.python_version(),
        "dependencies": dependencies,
        "dependency_versions": versions,
        "missing_dependencies": [name for name, installed in dependencies.items() if not installed],
        "account_configured": configured,
        "tool_count": tool_count,
    })
