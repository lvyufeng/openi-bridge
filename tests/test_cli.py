"""The bridge CLI and MCP share a single set of tool signatures."""

import asyncio
import io
import json
import sys
from unittest.mock import Mock

import pytest
from openi import task

from openi_bridge import cli, server


def invoke(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["openi-bridge", *args])
    return cli.main()


def test_stdio_default_and_official_dispatch(monkeypatch):
    start = Mock()
    monkeypatch.setattr(server, "main", start)
    assert invoke(monkeypatch) == 0
    start.assert_called_once_with()
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, "task", "remote", "kernel", "run", "--help")
    assert exc.value.code == 0
    assert start.call_count == 1


def test_cli_matches_registered_tools(monkeypatch, capsys):
    assert invoke(monkeypatch, "tools") == 0
    tools = json.loads(capsys.readouterr().out)["tools"]
    registered = asyncio.run(server.mcp.list_tools())
    assert {row["name"] for row in tools} == {t.name for t in registered}
    assert invoke(monkeypatch, "tools", "openi_image_save") == 0
    schema = json.loads(capsys.readouterr().out)["inputSchema"]
    assert "image_name" in schema["required"]
    assert schema["properties"]["confirm_public"]["default"] is False


@pytest.mark.parametrize("name, payload", [
    ("_client", "{}"),
    ("openi_missing", "{}"),
    ("openi_task_remote_shell", "[]"),
    ("openi_task_remote_shell", "not json"),
    ("openi_task_remote_shell", '{"command":"secret input"}'),
    ("openi_task_remote_shell", '{"command":"secret input","task_id":true}'),
    ("openi_task_remote_shell", '{"command":"secret input","task_id":7,"unknown":1}'),
    ("openi_start_task_raw", '{"repo":"a/b","payload_json":"{}","dry_run":"false"}'),
])
def test_bad_input_rejected_before_call(monkeypatch, capsys, name, payload):
    monkeypatch.setattr(server, "_client", lambda: pytest.fail("client used"))
    monkeypatch.setattr(task.remote, "shell", lambda **kw: pytest.fail("SDK used"))
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, "call", name, payload)
    assert exc.value.code == 2
    assert "secret input" not in capsys.readouterr().err


def test_stdin_async_call_and_status(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".openi"
    folder.mkdir()
    (folder / "token.json").write_text(json.dumps({"accounts": [
        {"username": "demo", "token": "fake", "endpoint": "https://example.invalid"}
    ]}))
    request = '{"task_id": 7, "command": "pwd"}'
    monkeypatch.setattr(sys, "stdin", io.StringIO(request))
    shell = Mock(return_value={"code": 0, "data": {"stdout": "/workspace"}})
    monkeypatch.setattr(task.remote, "shell", shell)
    assert invoke(monkeypatch, "call", "openi_task_remote_shell", "-", "--whoami", "demo") == 0
    assert json.loads(capsys.readouterr().out)["data"]["stdout"] == "/workspace"
    assert shell.call_args.kwargs["token"] == "fake"
    assert invoke(monkeypatch, "call", "openi_task_remote_shell", request, "--whoami", "missing") == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    shell.assert_called_once()


def test_sync_call_preserves_default_preview(monkeypatch, capsys):
    args = json.dumps({"repo": "a/b", "payload_json": '{"job_type":"DEBUG"}'})
    monkeypatch.setattr(server, "_client", lambda: pytest.fail("unexpected API call"))
    assert invoke(monkeypatch, "call", "openi_start_task_raw", args) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True
