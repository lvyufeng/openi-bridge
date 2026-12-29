"""Run the real public OpenI SDK against synthetic transport boundaries."""

import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest
from openi import TransferError
from openi.services import notebooks, remote_run, tasks
from openi.services.transfer.download import DownloadService
from openi.services.transfer.types import TransferResult
from openi.services.transfer.upload import UploadService

from openi_bridge import server, v4


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "fixture-access")

    async def deny(*args, **kwargs):
        pytest.fail("unexpected platform request")

    monkeypatch.setattr(httpx.AsyncClient, "send", deny)


def run(tool, **params):
    return json.loads(asyncio.run(tool(**params)))


def test_organization_resource_creation_discovery_and_readme(monkeypatch):
    uid = "12345678-abcd-4def-a987-123456789abc"
    requests = []

    async def send(self, request, **kwargs):
        path = request.url.path.removeprefix("/api/v1")
        requests.append((request.method, path, request.url.params))
        if path == "/orgs/team":
            return httpx.Response(200, request=request, json={"id": 5})
        if path == "/dataset/create/available_users":
            data = {"users": [{"name": "team", "id": 5, "is_organization": True}]}
        elif path == "/dataset/create":
            body = json.loads(request.content)
            assert body["owner_id"] == 5 and body["is_private"]
            data = {"id": uid}
        elif path in ("/dataset", "/dataset/readme"):
            assert request.url.params["dataset_id"] == uid
            data = {"id": uid} if path == "/dataset" else "readme"
        elif path == "/aimodel/list/accessible":
            assert request.url.params["owner_name"] == "team"
            assert request.url.params["visibility"] == "private"
            assert "engine" in request.url.params
            data = []
        elif path == "/compute/specs":
            assert request.url.params["internet_required"] == "true"
            assert request.url.params["work_server_number"] == "2"
            data = {"specs": [{"spec_id": 3}]}
        else:
            pytest.fail(path)
        return httpx.Response(200, request=request, json={"code": 0, "data": data})

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    orgs = run(server.openi_org_list, can_create="dataset")
    assert orgs["data"]["organizations"][0]["org_name"] == "team"
    assert run(server.openi_dataset_create, name="toy", org="team", private=True)["ok"]
    result = run(server.openi_dataset_info, full_name_or_id=uid, include_readme=True)
    assert result["data"]["readme"] == "readme"
    assert run(server.openi_model_list, owner_name="team", visibility="private", engine="pytorch")["ok"]
    assert run(server.openi_task_specs, internet_required=True, work_server_number=2)["ok"]
    assert len(requests) == 7


@pytest.mark.parametrize("kind", ["dataset", "model"])
def test_transfer_options_and_partial_error(kind, monkeypatch):
    async def download(service):
        assert service.user_args.file_name == ["a.py", "b.py"]
        assert service.user_args.max_workers == 3
        return TransferResult(succeeded=["a.py", "b.py"])

    async def upload(service):
        assert service.user_args.upload_name == "new.py"
        raise TransferError("failed fixture-access", TransferResult(failed=["src.py"], skipped=["x.py"]))

    monkeypatch.setattr(DownloadService, "run", download)
    monkeypatch.setattr(UploadService, "run", upload)
    get = getattr(server, f"openi_{kind}_download")
    put = getattr(server, f"openi_{kind}_upload")
    args = dict(full_name_or_id="team/toy")
    assert run(get, filename=["a.py", "b.py"], max_workers=3, **args)["ok"]
    assert not run(get, filename=[], **args)["ok"]
    assert not run(put, file_or_folder_path=["a", "b"], upload_name="new.py", **args)["ok"]
    result = run(put, file_or_folder_path="src.py", upload_name="new.py", **args)
    assert not result["ok"] and result["data"]["failed"] == ["src.py"]
    assert "fixture-access" not in str(result)


@pytest.mark.parametrize("receipt", [None, {"code": False}, {"code": 0, "data": {"failed": ["x"]}}])
def test_invalid_or_partial_receipt(receipt):
    result = json.loads(v4.invoke(lambda **kwargs: receipt))
    assert not result["ok"]


@pytest.fixture
def jupyter(monkeypatch):
    client = Mock()
    client.server_root.return_value = "/work"
    client.close.return_value = {}
    client.execute.return_value = dict(
        status="succeeded", stdout="2", stderr="", outputs=[], execution_count=1, results=[],
        truncated=False, rich_output_omitted=False,
    )
    for module in (notebooks, remote_run):
        monkeypatch.setattr(module, "JupyterClient", lambda *a, **kw: client)
    for module in (tasks, remote_run):
        monkeypatch.setattr(module, "resolve_connection", lambda *a, **kw: "https://test.invalid")
    return client


def test_execute_existing_task_python(jupyter):
    jupyter.request.return_value = {"type": "file"}
    for arg in ({"path": "job.py"}, {"code": "print(2)"}):
        report = run(server.openi_task_remote_exec, task_id="12", **arg)
        assert report["ok"] and report["data"]["task_id"] == 12
    assert jupyter.close.call_count == 2
    for bad in ({"path": "job.ipynb"}, {"local": "job.py", "code": "x"}, {"code": "x", "timeout": 0}):
        assert not run(server.openi_task_remote_exec, task_id=12, **bad)["ok"]
    assert jupyter.close.call_count == 2


def test_notebook_round_trip_and_selected_cells(jupyter, tmp_path):
    args = {"task_id": "12", "path": "test.ipynb"}
    note = {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": [
        {"cell_type": "markdown", "source": "Demo"}, {"cell_type": "code", "source": "print(2)"}
    ]}
    src = tmp_path / "source.ipynb"
    dest = tmp_path / "out.ipynb"
    src.write_text(json.dumps(note))
    jupyter.request.return_value = {"type": "directory", "content": [{"type": "notebook", "name": "test.ipynb"}]}
    assert run(server.openi_notebook_list, task_id=12)["data"]["items"][0]["name"] == "test.ipynb"
    jupyter.request.side_effect = [None, {"path": "test.ipynb"}]
    assert run(server.openi_notebook_upload, local_file=str(src), **args)["ok"]
    jupyter.request.side_effect = None
    jupyter.request.return_value = {"type": "notebook", "path": "test.ipynb", "content": note}
    assert run(server.openi_notebook_info, cell=2, **args)["data"]["cells"][0]["cell"] == 2
    assert run(server.openi_notebook_download, output=str(dest), **args)["ok"]
    assert json.loads(dest.read_text())["cells"] == note["cells"]
    assert not run(server.openi_notebook_download, output=str(dest), **args)["ok"]
    jupyter.request.reset_mock()
    for selector in (dict(cell=2), dict(through=2)):
        result = run(server.openi_notebook_run, **args, **selector)
        assert result["ok"] and result["data"]["selected_cells"] == [2]
    assert not run(server.openi_notebook_run, cell=1, through=2, **args)["ok"]
    assert all(c.args[0] == "GET" for c in jupyter.request.call_args_list)
