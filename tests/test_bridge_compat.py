"""Regressions in the bridge's legacy task, scheduler and resource tools."""

import asyncio
import json
import plistlib
import shlex
from unittest.mock import Mock

import pytest
from openi import task

from openi_bridge import server
from openi_bridge.client import OpenIClient, OpenIError


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "synthetic")


@pytest.mark.parametrize("kind", ["dataset", "model"])
def test_file_listing_default_and_per_endpoint_limit(kind, monkeypatch):
    call = Mock(return_value={"file_list": [{"FileName": "a.py"}], "has_next": True, "marker": "next"})
    monkeypatch.setattr(OpenIClient, "subject_files", call)
    result = json.loads(server.openi_list_subject_files("a/b", kind))
    assert result["ok"] and result["marker"] == "next" and result["files"][0]["name"] == "a.py"
    call.assert_called_once_with("a/b", kind, "", "", 1000)
    assert not json.loads(server.openi_list_subject_files("a/b", kind, page_size=1001))["ok"]
    assert not json.loads(server.openi_list_tasks(page_size=101))["ok"]
    call.assert_called_once()


@pytest.mark.parametrize("kind, prefix", [("dataset", "dataset"), ("model", "aimodel")])
def test_subject_identity(kind, prefix, monkeypatch):
    get = Mock(return_value={"id": "x"})
    monkeypatch.setattr(OpenIClient, "get_json", get)
    for subject, key in [("org/demo", "name"), ("12345678-abcd-4def-a987-123456789abc", "id")]:
        assert json.loads(server.openi_data_subject_info(subject, kind))["ok"]
        get.assert_called_with("/" + prefix, params={prefix + "_" + key: subject})


def test_task_filters_and_phase(monkeypatch):
    get = Mock(return_value={"tasks": [{"task": {"id": 5, "phase": "RUNNING"}}]})
    monkeypatch.setattr(OpenIClient, "get_json", get)
    result = json.loads(server.openi_list_tasks(
        query="test", job_type="TRAIN", phase=["RUNNING", "WAITING"], exclude_phase=["FAILED"]
    ))
    row = result["tasks"][0]
    assert row["phase"] == row["status"] == "RUNNING"
    params = get.call_args.kwargs["params"]
    assert params["q"] == "test" and params["job_type"] == "TRAIN"
    assert params["phase"] == ["RUNNING", "WAITING"] and params["exclude_phase"] == ["FAILED"]


@pytest.mark.parametrize("repeated", [True, False])
def test_repo_fallback_pages(monkeypatch, repeated):
    first = [{"repo_name": "else", "task": {"id": n}} for n in range(1, 101)]
    tail = [{"task": {"id": 101, "repo_full_name": "a/demo"}},
            {"repo_name": "demo", "owner_name": "other", "task": {"id": 102}}]
    listing = Mock(side_effect=[{"tasks": first, "total": 102},
                                {"tasks": first if repeated else tail, "total": 102}])
    monkeypatch.setattr(OpenIClient, "repo_tasks", Mock(side_effect=OpenIError("forbidden", 403)))
    monkeypatch.setattr(OpenIClient, "list_tasks", listing)
    result = json.loads(server.openi_list_repo_tasks("a/demo"))
    assert result["truncated"] is repeated
    assert result["tasks"] == ([] if repeated else tail[:1])
    assert listing.call_count == 2


def test_numeric_receipt_reusable_across_tools(monkeypatch):
    log = Mock(return_value={})
    shell = Mock(return_value={"code": 0})
    monkeypatch.setattr(OpenIClient, "task_log", log)
    monkeypatch.setattr(task.remote, "shell", shell)
    assert json.loads(server.openi_task_logs(7))["ok"]
    assert log.call_args.args[0] == "7"
    assert json.loads(asyncio.run(server.openi_task_remote_shell("7", "pwd")))["ok"]
    assert shell.call_args.kwargs["task_id"] == 7
    for value in (True, -1, "0", " ", "1.2"):
        assert not json.loads(asyncio.run(server.openi_task_remote_shell(value, "pwd")))["ok"]
    shell.assert_called_once()


def test_all_task_id_schemas_accept_both_receipt_forms():
    for item in asyncio.run(server.mcp.list_tools()):
        schema = getattr(item, "input_schema", None) or item.inputSchema
        task_id = schema["properties"].get("task_id")
        if task_id is not None:
            types = {entry["type"] for entry in task_id.get("anyOf", [task_id])}
            assert {"integer", "string"} <= types, item.name


def test_image_save_normalizes_string_task_id(monkeypatch):
    from openi import image

    save = Mock(return_value={"code": 0, "data": {"image_id": "fixture"}})
    monkeypatch.setattr(image, "save", save)
    report = asyncio.run(server.openi_image_save(
        "7", "test", "synthetic", "pytorch", "3.12", confirm_public=True,
    ))
    assert json.loads(report)["ok"] and save.call_args.kwargs["task_id"] == 7


def test_schedule_preserves_selector_in_both_jobs():
    who = "alice & bob"
    result = json.loads(server.openi_autopoint_schedule(whoami=who))
    assert result["ok"]
    plist = plistlib.loads(result["launchd_plist"].encode())
    assert plist["ProgramArguments"][-2:] == ["--whoami", who]
    for line in result["cron_lines"].splitlines():
        args = shlex.split(line)
        assert args[args.index("--whoami") + 1] == who
    other = json.loads(server.openi_autopoint_schedule(whoami=2))
    assert other["plist_path"] != result["plist_path"]
    assert "--whoami 2" in other["cron_lines"]
    assert not json.loads(server.openi_autopoint_schedule(whoami="a\nb"))["ok"]
