"""Bridge-owned command tree. Business commands share the registered MCP tools."""

from __future__ import annotations

import argparse
import getpass
import inspect
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import cli, server

_ALIASES = {"org": "o", "model": "m", "dataset": "d", "repo": "r", "image": "i",
            "task": "t", "shell": "sh", "files": "f", "kernel": "k"}
# Each route specifies only the tool and its positional arguments. Options come
# from the callable, so the MCP and terminal interfaces have the same defaults.
_ROUTES = {
    "whoami": ("accounts", ""),
    "org list": ("org_list", ""),
    "repo list": ("repo_list", "query"),
    "repo info": ("repo_info", "full_name"),
    "repo create": ("repo_create", "name"),
    "image list": ("image_list", "query"),
    "image save": ("image_save", "task_id"),
    "image status": ("image_status", "image_id"),
    "task types": ("task_types", ""),
    "task specs": ("task_specs", ""),
    "task balance": ("task_balance", ""),
    "task list": ("list_tasks", "query"),
    "task create-retrieve": ("task_create_retrieve", "idempotency_key"),
    "task info detail": ("get_task", "task_id"),
    "task info runtime": ("task_events", "task_id"),
    "task info endpoint-url": ("task_service_url", "task_id"),
    "task info debug-url": ("task_debug_url", "task_id"),
    "task info logs": ("task_logs", "task_id"),
    "task info output list": ("task_output_dir", "task_id"),
    "task info output download": ("task_download_output", "task_id file_name"),
    "task remote shell": ("task_remote_shell", "task_id command"),
}
for _resource in ("dataset", "model"):
    for _action, _args in (("list", "query"), ("info", "full_name_or_id"), ("create", "name"),
                           ("download", "full_name_or_id"), ("upload", "full_name_or_id file_or_folder_path")):
        _ROUTES[f"{_resource} {_action}"] = (f"{_resource}_{_action}", _args)
for _kind in ("debug", "train", "onlineinference"):
    _ROUTES[f"task create {_kind}"] = ("task_create", "")
for _action in ("stop", "restart", "delete"):
    _ROUTES[f"task {_action}"] = (f"{_action}_task", "task_id")
for _action in ("upload", "download"):
    _ROUTES[f"task remote files {_action}"] = (f"task_remote_{_action}", "task_id path target")
for _action in ("list", "create", "info", "run", "interrupt", "restart", "delete"):
    _args = "task_id" if _action in ("list", "create") else "task_id kernel_id"
    _ROUTES[f"task remote kernel {_action}"] = (f"task_kernel_{_action}", _args)


_EXTRA_FLAGS = {
    "include_readme": ("--readme",), "save_to": ("--dest",), "page_size": ("--page_size",),
    "local_dir": ("-d", "--local_dir"), "max_workers": ("-w", "--max_workers"),
    "filename": ("-f",), "upload_name": ("-n", "--upload_name"), "labels": ("--label",),
}
_MULTIPLE = {"tags", "tasks", "labels", "datasets", "models", "repo_boot_file_args", "phase", "exclude_phase"}
_TRAIN_ONLY = {"work_server_number", "repo_boot_file_args"}
_INFERENCE_ONLY = {"service_endpoint", "port"}


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("须为正整数")
    return number


def _boolean(value: str) -> bool:
    if value.lower() not in ("yes", "no", "true", "false", "1", "0"):
        raise argparse.ArgumentTypeError("须为 true 或 false")
    return value.lower() in ("1", "true", "yes")


def _options(parser, path: str, tool: str, positional: str):
    fn = getattr(server, "openi_" + tool)
    parser.description = inspect.getdoc(fn)
    params = inspect.signature(fn).parameters
    for name in positional.split():
        option = {"type": _positive} if name == "task_id" else {}
        if name == "command" or params[name].default is not inspect.Parameter.empty:
            option.update(nargs="?", default=argparse.SUPPRESS)
        parser.add_argument(name, **option)
    if tool in ("task_remote_shell", "list_tasks"):
        name = "command" if tool == "task_remote_shell" else "query"
        parser.add_argument("--" + name, dest="_alternative")

    required = set()
    hidden = set(positional.split())
    if tool == "task_create":
        kind = path.split()[-1]
        parser.set_defaults(job_type=kind.upper())
        hidden.add("job_type")
        if kind != "debug":
            required.update(("repo_full_name", "repo_boot_file"))
            hidden.add("time_limit_hours")
        else:
            hidden.add("repo_boot_file")
        if kind != "train":
            hidden.update(_TRAIN_ONLY)
        if kind != "onlineinference":
            hidden.update(_INFERENCE_ONLY)
        images = parser.add_mutually_exclusive_group(required=True)
    for name, param in params.items():
        if name in hidden:
            continue
        flags = ["--" + name.replace("_", "-"), *_EXTRA_FLAGS.get(name, ())]
        if name == "license" and tool in ("dataset_create", "model_create"):
            flags.append("--licenses")
        opts: dict[str, Any] = {
            "dest": name, "required": param.default is inspect.Parameter.empty or name in required,
        }
        if name == "recommend":
            opts.update(nargs="?", type=_boolean, const=True)
        elif isinstance(param.default, bool):
            opts.update(action="store_true")
        elif name in _MULTIPLE:
            opts.update(action="append")
        elif name in {"page", "page_size", "max_workers", "spec_id", "work_server_number", "lines", "output_limit"}:
            opts.update(type=_positive)
        elif name in {"base_line", "time_limit_hours", "port"}:
            opts.update(type=int)
        elif name in {"timeout", "ready_timeout", "wait_seconds"}:
            opts.update(type=float)
        elif name == "engine":
            opts.update(type=str.lower)
        if name == "confirm_public":
            opts.update(required=True, help="确认镜像可公开，不含凭据、私有数据或权重")
        target = images if tool == "task_create" and name in ("image_id", "external_image_url") else parser
        target.add_argument(*flags, **opts)
    if tool == "list_tasks":
        parser.set_defaults(page_size=12)
    if "max_workers" in params:
        parser.set_defaults(max_workers=10)
    if tool == "task_download_output":
        parser.set_defaults(save_to="./")


def _tree():
    root = argparse.ArgumentParser(prog="openi-bridge")
    groups = {}
    parsers = {"": root}
    for path in [*_ROUTES, "login", "logout", "notice", "handbook"]:
        parent = ""
        for word in path.split():
            key = f"{parent} {word}".strip()
            if key not in parsers:
                if parent not in groups:
                    groups[parent] = parsers[parent].add_subparsers()
                aliases = [_ALIASES[word]] if word in _ALIASES else []
                parsers[key] = groups[parent].add_parser(
                    word, aliases=aliases, argument_default=argparse.SUPPRESS, allow_abbrev=False,
                )
                parsers[key].set_defaults(_path=key)
            parent = key
        parser = parsers[path]
        parser.add_argument("--json", action="store_true", dest="_json", help="输出紧凑 JSON")
        if path in _ROUTES:
            _options(parser, path, *_ROUTES[path])
        elif path == "login":
            parser.add_argument("-t", "--token", help="省略时交互读取")
            parser.add_argument("-e", "--endpoint")
            parser.add_argument("--file")
        elif path == "logout":
            parser.add_argument("selector", nargs="?")
        elif path == "notice":
            modes = parser.add_mutually_exclusive_group()
            modes.add_argument("--on", action="store_true")
            modes.add_argument("--off", action="store_true")
            parser.add_argument("--whoami")
    return root, parsers


def _account(path: str, values: dict) -> dict:
    from openi import accounts

    if path == "login":
        if "token" not in values and "file" not in values:
            values["token"] = getpass.getpass("OpenI token: ")
        result = accounts.login(**values)
    elif path == "logout":
        result = accounts.logout(**values)
    else:
        result = accounts.notice(**values)
    return {**result, "ok": result.get("code") == 0}


def _handbook(parsers):
    path = Path("openi-cli-handbook.md")
    marker = "<!-- Generated by openi-bridge -->"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("手册目标不是普通文件")
    if path.exists():
        with path.open(encoding="utf-8") as reader:
            if reader.readline().strip() != marker:
                raise ValueError("已有同名文件，请先移走该文件")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=".", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            print(marker, "# openi-bridge", sep="\n\n", file=stream)
            for name in sorted([*_ROUTES, "login", "logout", "notice"]):
                print(f"\n## {name}\n\n~~~text\n{parsers[name].format_help()}~~~", file=stream)
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return {"ok": True, "path": str(path)}


def _call(parser, tool: str, values: dict) -> dict:
    from pydantic import ValidationError

    if "_alternative" in values:
        name = "command" if tool == "task_remote_shell" else "query"
        if name in values:
            parser.error(f"{name} 只能指定一次")
        values[name] = values.pop("_alternative")
    for name in _MULTIPLE.intersection(values):
        values[name] = [v.strip() for item in values[name] for v in item.split(",") if v.strip()]
    fn = getattr(server, "openi_" + tool)
    try:
        args = cli._arguments(fn).model_validate(values).model_dump(exclude_unset=True)
    except ValidationError as exc:
        problem = exc.errors(include_input=False)[0]
        parser.error(f"{problem['loc'][0]} {problem['msg']}")
    return json.loads(cli._invoke(fn, **args))


def main(argv: list[str]) -> int:
    root, parsers = _tree()
    values = vars(root.parse_args(argv))
    path = values.pop("_path", "")
    compact = values.pop("_json", False)
    try:
        if path in _ROUTES:
            result = _call(parsers[path], _ROUTES[path][0], values)
        elif path in ("login", "logout", "notice"):
            result = _account(path, values)
        elif path == "handbook":
            result = _handbook(parsers)
        else:
            parsers[path].print_help()
            return 0
    except (KeyboardInterrupt, EOFError):
        return 130
    except Exception as exc:
        # Avoid copying credentials or account file contents into error output.
        result = {"ok": False, "error": f"命令执行失败 ({type(exc).__name__})"}
    print(json.dumps(result, ensure_ascii=False, indent=None if compact else 2))
    return int(not result.get("ok", False))
