"""Exercise the real OpenI 4.0.0 SDK with fake platform and Jupyter endpoints."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest
from openi import accounts, image, task
from openi.core import auth as sdk_auth
from openi.core.errors import TaskError
from openi.services import remote_files

from openi_bridge import auth, server


@pytest.fixture(autouse=True)
def login(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "synthetic-key")
    monkeypatch.setenv("OPENI_ENDPOINT", "https://platform.invalid")
    monkeypatch.setattr(sdk_auth, "TOKEN_FILE_PATH", auth.token_file())

    async def offline(*args, **kwargs):
        pytest.fail("unexpected SDK network request")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)


def run(tool, **kwargs):
    return json.loads(asyncio.run(tool(**kwargs)))


def test_account_isolation_and_real_mcp_schema(monkeypatch):
    records = [
        {"endpoint": f"https://{name}.invalid", "token": f"key-{name}", "username": name}
        for name in ("alice", "bob")
    ]
    path = auth.token_file()
    path.parent.mkdir()
    saved = json.dumps({**records[0], "accounts": records})
    path.write_text(saved)
    monkeypatch.setattr(server.OpenIClient, "current_user", lambda c: {"site": c.creds.endpoint})

    def shell(**args):
        assert args["command"] == "pwd" and args["task_id"] == 7
        assert args["token"] == auth.resolve_credentials().token
        return {"code": 0, "data": {"site": args["endpoint"]}}

    monkeypatch.setattr(task.remote, "shell", shell)

    async def exercise():
        tools = {t.name: t for t in await server.mcp.list_tools()}
        item = tools["openi_task_remote_shell"]
        schema = getattr(item, "input_schema", None) or item.inputSchema
        assert "whoami" in schema["properties"]
        assert set(schema["required"]) == {"task_id", "command"}
        return await asyncio.gather(*[
            server.openi_task_remote_shell(7, "pwd", whoami=name)
            for name in ("bob", 1, 2, None)
        ])

    results = [json.loads(raw)["data"]["site"] for raw in asyncio.run(exercise())]
    assert results == [records[i]["endpoint"] for i in (1, 0, 1, 0)]
    assert json.loads(server.openi_whoami(whoami=2))["site"] == records[1]["endpoint"]
    assert json.loads(server.openi_whoami(whoami=3))["ok"] is False
    assert json.loads(server.openi_whoami())["site"] == records[0]["endpoint"]
    assert path.read_text() == saved


def test_accounts_do_not_echo_private_fields(monkeypatch):
    whoami = Mock(return_value={"username": "user", "token": "hidden", "accounts": [
        {"index": 1, "username": "user", "default": True, "token": "hidden"}
    ]})
    monkeypatch.setattr(accounts, "whoami", whoami)
    result = run(server.openi_accounts)
    assert result["data"]["accounts"][0]["index"] == 1
    assert "hidden" not in json.dumps(result)
    run(server.openi_accounts, switch=1)
    whoami.assert_called_with(switch=1)


def test_create_timeout_and_retrieve_use_same_key(monkeypatch):
    requests = []

    async def send(self, request, **kwargs):
        requests.append(request)
        if request.method == "POST":
            raise httpx.ReadTimeout("lost receipt", request=request)
        return httpx.Response(200, json={"code": 0, "data": {"id": 77}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    create = run(server.openi_task_create, job_type="DEBUG", compute_source="GPU",
                 spec_id=17, image_id="my-image")
    assert not create["ok"]
    key = create["idempotency_key"]
    assert key and len(requests) == 1
    assert requests[0].headers["Idempotency-Key"] == key
    assert requests[0].url.path == "/api/v1/ai_task/create"
    assert json.loads(requests[0].content)["spec_id"] == 17
    result = run(server.openi_task_create_retrieve, idempotency_key=key)
    assert result["ok"] and result["data"]["id"] == 77
    assert len(requests) == 2 and requests[1].method == "GET"
    assert requests[1].url.path == "/api/v1/ai_task/creation/idempotency"
    assert requests[1].url.params["idempotency_key"] == key


def test_explicit_key_and_bad_parameters(monkeypatch):
    args = dict(job_type="TRAIN", compute_source="NPU", spec_id=8,
                repo_full_name="team/project", repo_boot_file="train.py", image_id="img")
    assert not run(server.openi_task_create, **args, idempotency_key="short")["ok"]
    create = Mock(return_value={"code": 0, "data": {"id": 3}})
    monkeypatch.setattr(task, "create", create)
    result = run(server.openi_task_create, **args, idempotency_key="stable_key")
    assert result["ok"] and result["idempotency_key"] == "stable_key"
    assert create.call_count == 1 and create.call_args.kwargs["idempotency_key"] == "stable_key"


def test_public_image_requires_confirmation(monkeypatch):
    save = Mock(return_value={"code": 0, "data": {"image_id": "saved"}})
    monkeypatch.setattr(image, "save", save)
    args = dict(task_id=7, image_name="demo", description="clean env",
                framework="pytorch", python_version="3.12")
    assert not run(server.openi_image_save, **args)["ok"]
    save.assert_not_called()
    assert run(server.openi_image_save, confirm_public=True, **args)["ok"]
    assert "confirm_public" not in save.call_args.kwargs
    assert save.call_args.kwargs["image_name"] == "demo"


def test_remote_failure_does_not_retry_or_echo_tokens(monkeypatch):
    shell = Mock(side_effect=TaskError(
        "synthetic-key https://notebook.invalid/?token=private", "not_ready"
    ))
    monkeypatch.setattr(task.remote, "shell", shell)
    result = run(server.openi_task_remote_shell, task_id=2, command="pwd")
    assert not result["ok"] and result["error_type"] == "not_ready"
    assert "synthetic-key" not in str(result) and "private" not in str(result)
    shell.assert_called_once()
    shell.side_effect = None
    shell.return_value = {"code": 1, "msg": "command failed", "data": {"exit_code": 5}}
    failed = run(server.openi_task_remote_shell, task_id=2, command="false")
    assert not failed["ok"] and failed["data"]["exit_code"] == 5


@pytest.mark.parametrize("action", ["list", "create", "info", "run", "interrupt", "restart", "delete"])
def test_kernel_operations(monkeypatch, action):
    fn = getattr(server, "openi_task_kernel_" + action)
    kwargs = {"task_id": 7}
    if action not in ("list", "create"):
        kwargs["kernel_id"] = "k1"
    if action == "run":
        kwargs["code"] = "print(x)"
    if action == "create":
        kwargs["cwd"] = "src"
    operation = Mock(return_value={"code": 0, "data": {"kernel_id": "k1"}})
    monkeypatch.setattr(task.remote.kernel, "kernel_operation", operation)
    assert run(fn, **kwargs)["ok"]
    operation.assert_called_once()
    assert operation.call_args.args[:2] == ("execute" if action == "run" else action, 7)
    if "kernel_id" in kwargs:
        assert operation.call_args.args[2] == "k1"
    if action == "run":
        assert operation.call_args.kwargs["code"] == "print(x)"


def test_kernel_rejects_invalid_ids():
    result = run(server.openi_task_kernel_run, task_id=2, kernel_id="../bad", code="print(1)")
    assert not result["ok"] and result["error_type"] == "invalid_arguments"


def test_jupyter_files_round_trip_and_overwrite_guard(monkeypatch, tmp_path):
    contents = {}

    class Jupyter:
        def __init__(self, url):
            assert url == "https://notebook.invalid"

        def wait_ready(self, timeout):
            pass

        def request(self, method, path, body=None, **kwargs):
            name = path.partition("?")[0]
            assert name == "/api/contents/src/demo.py"
            if method == "PUT":
                contents[name] = body
            return contents.get(name)

        def close(self):
            return {}

    monkeypatch.setattr(remote_files, "resolve_connection", lambda **kw: "https://notebook.invalid")
    monkeypatch.setattr(remote_files, "JupyterClient", Jupyter)
    src, dest = tmp_path / "source.py", tmp_path / "dest.py"
    src.write_text("print(42)\n")
    remote = "src/demo.py"
    upload = dict(task_id=7, path=str(src), target=remote)
    download = dict(task_id=7, path=remote, target=str(dest))
    assert run(server.openi_task_remote_upload, **upload)["ok"]
    assert run(server.openi_task_remote_upload, **upload)["error_type"] == "file_exists"
    assert run(server.openi_task_remote_download, **download)["ok"]
    assert dest.read_bytes() == src.read_bytes()
    assert run(server.openi_task_remote_download, **download)["error_type"] == "file_exists"
    assert not run(server.openi_task_remote_download, task_id=7, path="../x")["ok"]
