"""Terminal entry point. With no arguments the process speaks MCP over stdio."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
from typing import Any, Callable

from pydantic import ConfigDict, ValidationError, create_model

_OFFICIAL = "login logout whoami notice org o dataset d model m repo r image i task t handbook".split()


def _arguments(fn: Callable[..., str]):
    """Use the same typed signature as MCP, rejecting extra keys and coercion."""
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


def main() -> int:
    if len(sys.argv) == 1:
        from . import server

        server.main()
        return 0
    if sys.argv[1] in _OFFICIAL:
        # The pinned SDK reads sys.argv itself, including aliases and exit codes.
        from openi.__main__ import main as official_main

        official_main()
        return 0

    parser = argparse.ArgumentParser(
        prog="openi-bridge",
        description="无参数启动 MCP stdio 服务，也可列出或调用工具。",
        epilog="OpenI 4.0.0 原生命令（支持 -h） " + " ".join(_OFFICIAL),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    listing = commands.add_parser("tools", help="列出工具或查询工具参数")
    listing.add_argument("name", nargs="?")
    call = commands.add_parser("call", help="用 JSON 调用工具")
    call.add_argument("name")
    call.add_argument("payload", nargs="?", default="{}", help="JSON 对象，- 从标准输入读取")
    call.add_argument("--whoami", help="本次调用使用的用户名或账号序号")
    args = parser.parse_args()

    from . import server

    tools = {
        name: fn for name, fn in inspect.getmembers(server, inspect.isfunction)
        if name.startswith("openi_") and fn.__module__ == server.__name__
    }
    if args.name is None:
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
        values = model.model_validate(_parse_input(parser, args)).model_dump(exclude_unset=True)
    except ValidationError as exc:
        problem = exc.errors(include_input=False)[0]
        parser.error(f"{problem['loc'][0]} {problem['msg']}")
    result = fn(**values)
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    print(result)
    try:
        report = json.loads(result)
    except json.JSONDecodeError:  # The offline resource catalogue returns prose.
        return 0
    return int(isinstance(report, dict) and report.get("ok") is False)


if __name__ == "__main__":
    raise SystemExit(main())
