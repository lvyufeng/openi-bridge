"""Terminal entry point. With no arguments the process speaks MCP over stdio."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

_COMMANDS = "login logout whoami notice org o dataset d model m repo r image i task t handbook".split()
_FOLLOW_ATTEMPTS = 3
_FOLLOW_RETRY_DELAY = 0.5
_RECIPE_LIMIT = 65536
_RECIPE_READ_LIMIT = 65537


def _arguments(fn: Callable[..., str]):
    """Use the same typed signature as MCP, rejecting extra keys and coercion."""
    from pydantic import ConfigDict, create_model

    signature = inspect.signature(fn, eval_str=True)
    fields = {
        name: (p.annotation, ... if p.default is inspect.Parameter.empty else p.default)
        for name, p in signature.parameters.items()
    }
    return create_model(
        fn.__name__, __config__=ConfigDict(extra="forbid", strict=True, allow_inf_nan=False), **fields
    )


def _parse_input(parser: argparse.ArgumentParser, args: argparse.Namespace) -> dict[str, Any]:
    try:
        data = json.loads(sys.stdin.read() if args.payload == "-" else args.payload)
    except (ValueError, OSError):
        parser.error("参数必须是有效 JSON")
    if not isinstance(data, dict):
        parser.error("参数必须是 JSON 对象")
    if args.whoami is not None:
        if "whoami" in data:
            parser.error("账号只能在 --whoami 和 JSON 中指定一次")
        data["whoami"] = args.whoami
    return data


def _version() -> str:
    try:
        from .diagnostics import _version as current
    except Exception:
        return "unknown"
    try:
        return current()
    except Exception:
        return "unknown"


def _invoke(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return result


def _accepts(fn: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(name)
    if parameter is not None and parameter.kind is not inspect.Parameter.POSITIONAL_ONLY:
        return True
    return any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())


def _text(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def _report(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        return result
    if not isinstance(result, str):
        return None
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _whoami(args: argparse.Namespace) -> dict[str, Any]:
    value = getattr(args, "whoami", None)
    return {"whoami": value} if value is not None else {}


def _read_stdin(parser: argparse.ArgumentParser) -> str:
    try:
        text = sys.stdin.read(_RECIPE_READ_LIMIT)
    except Exception:
        parser.error("无法从标准输入读取文本")
    if len(text) > _RECIPE_LIMIT:
        parser.error("配方文件过大：超过大小限制（65536 字符）")
    return text


def _read_recipe_file(parser: argparse.ArgumentParser, filename: str) -> str:
    try:
        with Path(filename).open(encoding="utf-8") as handle:
            text = handle.read(_RECIPE_READ_LIMIT)
    except Exception:
        parser.error("无法读取配方文件")
    if len(text) > _RECIPE_LIMIT:
        parser.error("配方文件过大：超过大小限制（65536 字符）")
    return text


def _follow(server: Any, args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    fn = getattr(server, "openi_task_follow", None)
    if not callable(fn):
        parser.error("当前版本未提供 follow 工具")
    cursor: Any = getattr(args, "cursor", None)
    lines_limit = getattr(args, "lines", None)
    failures = 0
    supports_lines = _accepts(fn, "lines")
    while True:
        kwargs: dict[str, Any] = {"cursor": cursor, "timeout": 5, **_whoami(args)}
        if supports_lines and lines_limit is not None:
            kwargs["lines"] = lines_limit
        try:
            result = _invoke(fn, args.task_id, **kwargs)
        except KeyboardInterrupt:
            return 130
        except Exception:
            report: dict[str, Any] | None = {
                "ok": False,
                "retryable": False,
                "error": "任务跟踪失败",
            }
            text = report["error"]
        else:
            report = _report(result)
            text = _text(result)
        if report is None:
            print(text, file=sys.stderr, flush=True)
            return 1
        lines = report.get("lines") or []
        if not isinstance(lines, list):
            lines = [lines]
        for line in lines:
            print(line, flush=True)
        if report.get("gap_possible") is True:
            print(
                "警告：任务输出可能存在缺口（gap_possible=true，内容可能不完整）",
                file=sys.stderr,
                flush=True,
            )
        if report.get("ok") is False:
            print(report.get("error") or text or "任务跟踪失败", file=sys.stderr, flush=True)
            if report.get("retryable") is not True:
                return 1
            failures += 1
            if failures >= _FOLLOW_ATTEMPTS:
                return 1
            try:
                time.sleep(_FOLLOW_RETRY_DELAY)
            except KeyboardInterrupt:
                return 130
            continue
        failures = 0
        next_cursor = report.get("cursor")
        if next_cursor is not None:
            cursor = next_cursor
        if report.get("terminal") is True and report.get("has_more") is not True:
            return 0


def _recipe(server: Any, args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    fn = getattr(server, "openi_task_recipe", None)
    if not callable(fn):
        parser.error("当前版本未提供 recipe 工具")
    account = _whoami(args)
    if args.save is not None:
        if args.file is not None:
            parser.error("FILE 与 --save 不能同时指定")
        if args.confirm:
            parser.error("--save 只保存预览通过的配方，不能与 --confirm 同时使用")
        target = Path(args.save)
        if target.exists() or target.is_symlink():
            parser.error("目标配方文件已存在，禁止覆盖")
        yaml_text = _read_stdin(parser)
        try:
            result = _invoke(fn, yaml_text, False, args.run_id, **account)
        except Exception:
            print("配方预览失败", file=sys.stderr)
            return 1
        report = _report(result)
        if report is None or report.get("ok") is not True:
            print(_text(result), file=sys.stderr if report is None else sys.stdout)
            return 1
        try:
            with target.open("x", encoding="utf-8") as handle:
                handle.write(yaml_text)
        except FileExistsError:
            parser.error("目标配方文件已存在，禁止覆盖")
        except OSError:
            print("无法保存配方文件", file=sys.stderr)
            return 1
        print(_text(result))
        return 0
    if args.file is None:
        parser.error("请提供配方 FILE，或使用 recipe --save FILE")
    if args.file == "-":
        yaml_text = _read_stdin(parser)
    else:
        yaml_text = _read_recipe_file(parser, args.file)
    try:
        result = _invoke(fn, yaml_text, bool(args.confirm), args.run_id, **account)
    except Exception:
        print("配方执行失败", file=sys.stderr)
        return 1
    print(_text(result))
    report = _report(result)
    return int(isinstance(report, dict) and report.get("ok") is False)


def main() -> int:
    if len(sys.argv) == 1:
        from . import server

        server.main()
        return 0
    if sys.argv[1] in _COMMANDS:
        from . import native

        return native.main(sys.argv[1:])

    parser = argparse.ArgumentParser(
        prog="openi-bridge",
        description="无参数启动 MCP stdio 服务，也可列出或调用工具。",
        epilog="本机桥接解析的兼容命令（支持 -h） " + " ".join(_COMMANDS),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    commands = parser.add_subparsers(dest="action", required=True)
    listing = commands.add_parser("tools", help="列出工具或查询工具参数")
    listing.add_argument("name", nargs="?")
    call = commands.add_parser("call", help="用 JSON 调用工具")
    call.add_argument("name")
    call.add_argument("payload", nargs="?", default="{}", help="JSON 对象，- 从标准输入读取")
    call.add_argument("--whoami", help="本次调用使用的用户名或账号序号")
    follow = commands.add_parser("follow", help="持续跟踪任务输出")
    follow.add_argument("task_id", help="任务 ID")
    follow.add_argument("--cursor", help="从指定游标开始跟踪")
    follow.add_argument("--lines", type=int, help="每次读取的最大行数")
    follow.add_argument("--whoami", help="本次调用使用的用户名或账号序号")
    recipe = commands.add_parser("recipe", help="预览、执行或保存 YAML 任务配方")
    recipe.add_argument("file", nargs="?", help="YAML 配方文件，- 从标准输入读取")
    recipe.add_argument("--save", metavar="FILE", help="从标准输入读取配方，经预览校验后保存")
    recipe.add_argument("--confirm", action="store_true", help="确认创建任务")
    recipe.add_argument("--run-id", help="本次运行使用的标识")
    recipe.add_argument("--whoami", help="本次调用使用的用户名或账号序号")
    commands.add_parser("doctor", help="离线检查本地版本、依赖、账号和可用工具")
    args = parser.parse_args()

    if args.action == "doctor":
        try:
            from .diagnostics import openi_doctor

            result = openi_doctor()
        except Exception:
            print("无法执行离线检查", file=sys.stderr)
            return 1
        print(result)
        try:
            report = json.loads(result)
        except (TypeError, ValueError):
            return 0
        return int(isinstance(report, dict) and report.get("ok") is False)

    from . import server

    if args.action == "follow":
        return _follow(server, args, parser)
    if args.action == "recipe":
        return _recipe(server, args, parser)

    tools = {
        name: fn for name, fn in inspect.getmembers(server, inspect.isfunction)
        if name.startswith("openi_") and fn.__module__ == server.__name__
    }
    if args.action == "tools" and args.name is None:
        rows = [
            {"name": name, "description": (inspect.getdoc(fn) or "").split("\n")[0]}
            for name, fn in tools.items()
        ]
        print(json.dumps({"count": len(rows), "tools": rows}, ensure_ascii=False, indent=2))
        return 0
    if args.name not in tools:
        parser.error("未知工具，请用 openi-bridge tools 查询")
    fn = tools[args.name]
    model = _arguments(fn)
    if args.action == "tools":
        info = {"name": args.name, "description": inspect.getdoc(fn), "inputSchema": model.model_json_schema()}
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    try:
        from pydantic import ValidationError

        values = model.model_validate(_parse_input(parser, args)).model_dump(exclude_unset=True)
    except ValidationError as exc:
        problem = exc.errors(include_input=False)[0]
        parser.error(f"{problem['loc'][0]} {problem['msg']}")
    try:
        result = _invoke(fn, **values)
    except Exception:
        print("工具调用失败", file=sys.stderr)
        return 1
    print(result)
    try:
        report = json.loads(result)
    except json.JSONDecodeError:  # The offline resource catalogue returns prose.
        return 0
    return int(isinstance(report, dict) and report.get("ok") is False)


if __name__ == "__main__":
    raise SystemExit(main())
