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


def test_follow_retries_cursor_and_drains_terminal_tail(monkeypatch, capsys):
    calls, pages = [], [
        {"ok": True, "cursor": 3, "terminal": False, "has_more": True, "lines": ["head"]},
        {"ok": False, "retryable": True, "cursor": 3, "error": "connection reset"},
        {"ok": True, "cursor": 4, "terminal": True, "has_more": True, "lines": ["more"]},
        {"ok": True, "cursor": 5, "terminal": True, "has_more": False, "lines": ["tail"]},
    ]
    async def follow(task_id, **kwargs):
        calls.append((task_id, kwargs["cursor"]))
        assert kwargs["timeout"] == 5
        return json.dumps(pages.pop(0))
    monkeypatch.setattr(server, "openi_task_follow", follow)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)
    assert invoke(monkeypatch, "follow", "7") == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["head", "more", "tail"]
    assert "connection reset" in captured.err
    assert calls == [("7", None), ("7", 3), ("7", 3), ("7", 4)]


def test_version_and_doctor_offline(monkeypatch, tmp_path, capsys):
    from openi_bridge import __version__
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENI_TOKEN", raising=False)
    monkeypatch.setattr(server, "_client", lambda: pytest.fail("unexpected API call"))
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, "--version")
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"openi-bridge {__version__}"
    assert invoke(monkeypatch, "doctor") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["account_configured"] is False
    assert report["tool_count"] == len(asyncio.run(server.mcp.list_tools())) > 0
    secret = "doctor-secret-token"
    folder = tmp_path / ".openi"
    folder.mkdir()
    (folder / "token.json").write_text(json.dumps(
        {"token": secret, "endpoint": "https://example.invalid"}))
    assert invoke(monkeypatch, "doctor") == 0
    out = capsys.readouterr().out
    assert json.loads(out)["account_configured"] is True
    assert secret not in out and "example.invalid" not in out


def test_recipe_cli_save_preview_and_rejections(monkeypatch, tmp_path, capsys):
    import yaml
    from openi_bridge import recipes

    monkeypatch.setattr(recipes.v4, "invoke", lambda *a, **k: pytest.fail("platform called"))
    text = "task:\n  job_type: DEBUG\n  compute_source: CPU\n  spec_id: 1\n  image_id: base-image\n"
    target = tmp_path / "recipe.yaml"
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    assert invoke(monkeypatch, "recipe", "--save", str(target)) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["ok"] is True and preview["dry_run"] is True and preview["count"] == 1
    saved = target.read_text(encoding="utf-8")
    assert saved == text and yaml.safe_load(saved)["task"]["job_type"] == "DEBUG"

    monkeypatch.setattr(sys, "stdin", io.StringIO("task: {}\n"))
    with pytest.raises(SystemExit) as exc:
        invoke(monkeypatch, "recipe", "--save", str(target))
    assert exc.value.code == 2
    assert target.read_text(encoding="utf-8") == text
    assert "禁止覆盖" in capsys.readouterr().err

    assert invoke(monkeypatch, "recipe", str(target), "--confirm") == 1
    output = capsys.readouterr()
    assert "run_id" in output.out + output.err


def test_doctor_missing_dependency(monkeypatch, capsys):
    from openi_bridge import diagnostics
    monkeypatch.setattr(diagnostics, "_dependency", lambda module, package: (False, None))
    assert invoke(monkeypatch, "doctor") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False and report["missing_dependencies"]
