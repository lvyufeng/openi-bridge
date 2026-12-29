"""Offline lifecycle and guard checks using the public MCP callables."""

import asyncio
import json
from unittest.mock import Mock, call

import httpx
import openi
import pytest

from openi_bridge import operations, server
from openi_bridge.client import OpenIClient, OpenIError


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "fake-workflow-key")

    def deny(*args, **kw):
        pytest.fail("unexpected HTTP request")

    for client in (httpx.Client, httpx.AsyncClient):
        monkeypatch.setattr(client, "send", deny)


def run(tool, *args, **kwargs):
    return json.loads(asyncio.run(tool(*args, **kwargs)))


@pytest.mark.parametrize("states,until,timeout,ok", [
    (["WAITING", "RUNNING"], "RUNNING", 2, True),
    (["WAITING"], "RUNNING", 0, False),
    (["FAILED"], "RUNNING", 2, False),
    (["FAILED"], "TERMINAL", 2, True),
    (["SUCCEEDED"], "TERMINAL", 2, True),
])
def test_wait(monkeypatch, states, until, timeout, ok):
    brief = Mock(side_effect=[{"phase": s} for s in states])
    monkeypatch.setattr(OpenIClient, "task_brief", brief)
    monkeypatch.setattr(operations.time, "sleep", lambda _: None)
    report = run(server.openi_task_wait, 12, until=until, timeout=timeout, interval=1)
    assert report["ok"] == ok and report["status"] == states[-1]
    assert report["timed_out"] == (timeout == 0)
    assert brief.call_count == len(states)
    if states[-1] == "FAILED":
        assert report["task_succeeded"] is False


def test_monitor_is_partial_and_diagnosis_has_evidence(monkeypatch):
    monkeypatch.setattr(OpenIClient, "task", Mock(return_value={"task": {
        "phase": "FAILED", "failed_reason": "failed at https://test.invalid/file?signature=private",
        "stop_source": "node",
    }}))
    monkeypatch.setattr(OpenIClient, "task_log", Mock(return_value=["CUDA out of memory", "fake-workflow-key"]))
    monkeypatch.setattr(OpenIClient, "task_loss", Mock(return_value={"loss": [0.8, 0.4]}))
    monkeypatch.setattr(OpenIClient, "task_resource_usage", Mock(side_effect=OpenIError("unavailable")))
    monkeypatch.setattr(OpenIClient, "task_operation_profile", Mock(return_value=[]))
    report = run(server.openi_task_monitor, "12")
    assert report["partial"] and report["errors"]["resources"]
    assert report["loss"]["loss"] == [0.8, 0.4]
    assert "fake-workflow-key" not in str(report)
    assert report["task"]["stop_source"] == "node" and "signature" not in str(report)
    finding = run(server.openi_task_diagnose, 12)["findings"][0]
    assert finding["source"] == "logs" and "memory" in finding["matched"]


@pytest.mark.parametrize("action,wire", [("stop", "stop"), ("restart", "restart"), ("delete", "del")])
def test_batch_confirmation_isolation_and_continuation(monkeypatch, action, wire):
    verified = Mock(side_effect=[{"ok": True}, OpenIError("failed"), {"ok": False}])
    monkeypatch.setattr(OpenIClient, "task_action_verified", verified)
    batch = server.openi_task_batch
    assert run(batch, [7, "7", 8], action=action)["dry_run"]
    for ids in ([], [7, " "], [7, "0"], list(range(1, 52))):
        assert not run(batch, ids, action=action, confirm=True)["ok"]
    verified.assert_not_called()
    report = run(batch, [7, "7", "007", 8, 9], action=action, confirm=True, wait_seconds=1)
    assert not report["ok"] and report["succeeded"] == 1 and report["failed"] == 2
    assert verified.call_args_list == [call(wire, key, wait_seconds=1) for key in ("7", "8", "9")]


def test_batch_query(monkeypatch):
    monkeypatch.setattr(OpenIClient, "task", Mock(return_value={"status": "RUNNING"}))
    report = run(server.openi_task_batch, [2, 3])
    assert report["ok"] and report["results"][0]["status"] == "RUNNING"


SOURCE = {
    "id": 8, "display_job_name": "do-not-reuse", "idempotency_key": "old-key-not-reused",
    "job_type": "TRAIN", "compute_source": "GPU", "spec": {"id": 61},
    "image_id": "demo", "external_image_url": "", "repo_full_name": "team/demo",
    "repo_boot_file": "train.py",
    "repo_branch_name": "main", "repo_commit_id": "123",
    "repo_boot_file_args": [{"label": "epochs", "value": "3"}],
    "dataset_list": [{"owner_name": "team", "dataset_name": "samples"}],
    "pretrain_model_list": [{"full_name": "team/base"}],
}


def test_clone_never_resubmits_source_or_unconfirmed_tasks(monkeypatch):
    create = Mock(return_value={"code": 0, "data": {"id": 13}})
    monkeypatch.setattr(OpenIClient, "task", Mock(return_value={"task": SOURCE}))
    monkeypatch.setattr(openi.task, "create", create)
    clone = server.openi_task_clone
    preview = run(clone, 8, overrides={"repo_branch_name": "dev"})
    assert preview["dry_run"]
    assert "repo_commit_id" not in preview["params"]
    assert not run(clone, 8, overrides={"token": "ignored"}, confirm=True)["ok"]
    assert not run(clone, 8, overrides={"image_id": None}, confirm=True)["ok"]
    create.assert_not_called()
    report = run(clone, 8, overrides={"spec_id": 62}, confirm=True, idempotency_key="clone-demo")
    assert report["ok"] and report["idempotency_key"] == "clone-demo"
    create.assert_called_once()
    kw = create.call_args.kwargs
    assert kw["spec_id"] == 62 and kw["repo_boot_file_args"] == ["epochs=3"]
    assert kw["datasets"] == ["team/samples"] and kw["models"] == ["team/base"]
    assert not kw["display_job_name"] and kw["idempotency_key"] == "clone-demo"


@pytest.mark.parametrize("extra,ok", [
    ({}, True), ({"budget": 11}, False), ({"hours": 2}, False), ({"spec_id": 1}, False),
    ({"external_image_url": "example.invalid/image"}, False), ({"hours": 0}, False),
])
def test_read_only_preflight(monkeypatch, extra, ok):
    spec = {"spec_id": 61, "price": {"unit_price": 3}, "acc_cards_num": 2,
            "allowed_work_server_numbers": [1, 2]}
    specs = Mock(return_value={"code": 0, "data": {"specs": [spec]}})
    monkeypatch.setattr(openi.task, "specs", specs)
    monkeypatch.setattr(openi.task, "balance", Mock(return_value={"code": 0, "data": {"balance": 14}}))
    monkeypatch.setattr(openi.repo, "info", Mock(return_value={"code": 0, "data": {"repository": {"id": 3}}}))
    monkeypatch.setattr(OpenIClient, "repo_contents", Mock(return_value=[{"type": "file", "name": "train.py"}]))
    monkeypatch.setattr(openi.dataset, "info", Mock(return_value={"code": 0, "data": {"id": "sample"}}))
    args = dict(job_type="TRAIN", compute_source="GPU", spec_id=61, image_id="toy",
                work_server_number=2, repo_full_name="a/b", repo_boot_file="train.py", datasets=["a/toy"])
    result = run(server.openi_task_preflight, **{**args, **extra})
    assert result["ok"] is ok
    if ok:
        assert result["checks"]["estimated_points"] == 12
        assert specs.call_args.kwargs["image_id"] == "toy"


@pytest.mark.parametrize("balance,price,cards,hours", [
    (100, 5, 4, 5), (10, 1, 1, 10), (0.3, 0.1, 1, 3), (0.299, 0.1, 1, 2.9),
])
def test_runtime_whole_machine_decimal_blocks(monkeypatch, balance, price, cards, hours):
    info = {"point_account": {"balance": balance},
            "specs": {"all": [{"id": 1, "unit_price": price, "acc_cards_num": cards}]}}
    monkeypatch.setattr(OpenIClient, "creation_info", Mock(return_value=info))
    row = json.loads(server.openi_estimate_runtime(compute_sources=["GPU"]))["estimates"][0]
    assert row["hours"] == hours
    assert row["price_per_hour"] == price * cards
    assert row["price_per_card_hour"] == price


def test_preflight_verifies_exact_ref_and_decimal_budget(monkeypatch):
    def result(data):
        return Mock(return_value={"code": 0, "data": data})

    spec = {"spec_id": 61, "price": {"unit_price": 0.1}, "acc_cards_num": 1}
    monkeypatch.setattr(openi.task, "specs", result({"specs": [spec]}))
    monkeypatch.setattr(openi.task, "balance", result({"balance": 0.3}))
    monkeypatch.setattr(openi.repo, "info", result({"repository": {"id": 7}, "branches": ["main"]}))
    commits = Mock(return_value=[{"sha": "a" * 40}])
    files = Mock(return_value=[{"type": "file", "name": "run.py"}])
    monkeypatch.setattr(OpenIClient, "repo_commits", commits)
    monkeypatch.setattr(OpenIClient, "repo_contents", files)
    args = dict(job_type="TRAIN", compute_source="GPU", spec_id=61, image_id="toy",
                repo_full_name="team/proj", repo_boot_file="scripts/run.py", repo_commit_id="aaaaaaa",
                repo_branch_name="main", repo_boot_file_args=["epochs=3"], idempotency_key="trial_001",
                hours=3, budget=0.3)
    preflight = server.openi_task_preflight
    report = run(preflight, **args)
    assert report["ok"] and report["checks"]["estimated_points"] == 0.3
    files.assert_called_once_with("team/proj", ref="a" * 40, path="scripts")
    for change in (dict(budget=0.299), dict(hours=3.1), dict(repo_branch_name="missing"),
                   dict(repo_boot_file="../run.py"), dict(repo_boot_file="absent.py"),
                   dict(repo_commit_id="badcommit"), dict(idempotency_key="bad"),
                   dict(repo_boot_file_args=["oops"]), dict(port=8200), dict(time_limit_hours=25)):
        assert not run(preflight, **(args | change))["ok"], change
    files.return_value = [{"type": "dir", "name": "run.py"}]
    assert not run(preflight, **args)["ok"]
