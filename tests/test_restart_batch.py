"""Offline regression tests for verified restarts and batch receipt accounting."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openi_bridge import operations
from openi_bridge.client import OpenIClient, OpenIError


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _SyntheticRequests:
    """Route synthetic requests without a live client or network access."""

    def __init__(self):
        self.calls = []
        self._handlers = {}

    def add(self, method, path, handler):
        self._handlers[(method, path)] = handler
        return self

    def __call__(self, method, path, *, params=None, json_body=None, data=None,
                 raise_for_status=True, timeout=None):
        query = dict(params or {})
        self.calls.append((method, path, query, json_body))
        handler = self._handlers.get((method, path))
        if handler is None:
            raise AssertionError(f"unexpected synthetic request {method} {path} {query}")
        return _FakeResponse(handler(query, json_body))


def _offline_client(requests_):
    instance = OpenIClient.__new__(OpenIClient)
    instance.creds = SimpleNamespace(token="synthetic-token", has_token=True)
    instance.request = requests_
    return instance


def _task_payload(phase, job_type="DEBUG", task_id=None):
    task = {"phase": phase, "status": phase, "job_type": job_type}
    if task_id is not None:
        task["id"] = task_id
    return {**task, "task": dict(task)}


def _register_reads(requests_, handler):
    requests_.add("GET", "/ai_task/brief", handler)
    requests_.add("GET", "/ai_task", handler)
    return requests_


def _post_index(requests_):
    return next(
        index for index, call in enumerate(requests_.calls)
        if call[0] == "POST" and call[1] == "/ai_task/restart"
    )


def test_restart_confirms_status_of_returned_new_task_id():
    requests_ = _SyntheticRequests()

    def read(query, _body):
        task_id = str(query.get("id"))
        if task_id == "200":
            return _task_payload("waiting", task_id=200)
        return _task_payload("stopped", task_id=100)

    _register_reads(requests_, read)
    requests_.add(
        "POST",
        "/ai_task/restart",
        lambda _query, _body: {"code": 0, "msg": "ok", "data": {"id": 200}},
    )

    report = _offline_client(requests_).task_action_verified(
        "restart", 100, wait_seconds=0, interval=0.01,
    )

    assert report["ok"] is True
    assert report["status"] == "WAITING"
    post_index = _post_index(requests_)
    before = [str(call[2].get("id")) for call in requests_.calls[:post_index]
              if call[0] == "GET" and call[1] in ("/ai_task", "/ai_task/brief")]
    after = [str(call[2].get("id")) for call in requests_.calls[post_index + 1:]
             if call[0] == "GET" and call[1] in ("/ai_task", "/ai_task/brief")]
    assert before and set(before) == {"100"}
    assert after == ["200"]


def test_restart_new_task_id_timeout_reports_observed_new_status():
    requests_ = _SyntheticRequests()

    def read(query, _body):
        task_id = str(query.get("id"))
        return _task_payload("stopped", task_id=int(task_id))

    _register_reads(requests_, read)
    requests_.add(
        "POST",
        "/ai_task/restart",
        lambda _query, _body: {"code": 0, "msg": "ok", "data": {"id": 200}},
    )

    report = _offline_client(requests_).task_action_verified(
        "restart", 100, wait_seconds=0, interval=0.01,
    )

    assert report["ok"] is False
    assert report["status_at_timeout"] == "STOPPED"
    post_index = _post_index(requests_)
    after = [str(call[2].get("id")) for call in requests_.calls[post_index + 1:]
             if call[0] == "GET" and call[1] in ("/ai_task", "/ai_task/brief")]
    assert after == ["200"]


def test_restart_does_not_execute_for_train_task():
    requests_ = _SyntheticRequests()
    _register_reads(
        requests_,
        lambda query, _body: _task_payload(
            "stopped", "TRAIN", task_id=int(query.get("id", 0)),
        ),
    )
    requests_.add(
        "POST",
        "/ai_task/restart",
        lambda _query, _body: {"code": 0, "msg": "ok", "data": {"id": 200}},
    )

    try:
        report = _offline_client(requests_).task_action_verified(
            "restart", 100, wait_seconds=0, interval=0.01,
        )
    except (OpenIError, ValueError):
        pass
    else:
        assert report["ok"] is False
        assert report.get("error") or report.get("status_at_timeout")

    assert any(call[0] == "GET" for call in requests_.calls)
    assert not [call for call in requests_.calls if call[0] != "GET"]


@pytest.mark.parametrize(
    "receipt",
    [
        {"code": 0, "msg": "ok", "data": {"id": 100}},
        {"code": 0, "msg": "ok"},
    ],
    ids=["same-id", "legacy-no-id"],
)
def test_restart_same_id_receipt_keeps_polling_original_task(receipt):
    requests_ = _SyntheticRequests()
    state = {"restarted": False}

    def read(query, _body):
        return _task_payload(
            "running" if state["restarted"] else "stopped",
            task_id=int(query.get("id", 0)),
        )

    _register_reads(requests_, read)

    def restart(_query, _body):
        state["restarted"] = True
        return receipt

    requests_.add("POST", "/ai_task/restart", restart)

    report = _offline_client(requests_).task_action_verified(
        "restart", 100, wait_seconds=0, interval=0.01,
    )

    assert report["ok"] is True
    assert report["status"] == "RUNNING"
    assert report["status_before"] == "STOPPED"
    post_index = _post_index(requests_)
    after = [str(call[2].get("id")) for call in requests_.calls[post_index + 1:]
             if call[0] == "GET" and call[1] in ("/ai_task", "/ai_task/brief")]
    assert after and set(after) == {"100"}


class _BatchClient:
    def __init__(self, results):
        self._results = results
        self.calls = []
        self.creds = SimpleNamespace(token="synthetic-token")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def task_action_verified(self, action, task_id, wait_seconds=30.0, interval=2.0):
        self.calls.append((action, str(task_id), wait_seconds))
        return self._results[str(task_id)]


def _large_receipt_result(ok, task_id):
    result = {
        "ok": ok,
        "action": "restart",
        "task_id": task_id,
        "polls": 1,
        "payload": {"id": int(task_id) + 100, "blob": "receipt-" + "x" * 20000},
    }
    if ok:
        result["status"] = "WAITING"
    else:
        result["status_at_timeout"] = "STOPPED"
        result["error"] = "timeout"
    return result


def test_batch_large_success_receipt_is_counted_as_success(monkeypatch):
    result = _large_receipt_result(True, "7")
    fake = _BatchClient({"7": result})
    monkeypatch.setattr(operations, "OpenIClient", lambda: fake)

    report = json.loads(
        operations.openi_task_batch(["7"], action="restart", confirm=True, wait_seconds=0)
    )

    assert report["ok"] is True
    assert report["succeeded"] == 1
    assert report["failed"] == 0
    assert report["results"][0]["ok"] is True
    assert result["payload"]["blob"] not in json.dumps(report, ensure_ascii=False)


def test_batch_large_success_and_failure_receipts_keep_counts(monkeypatch):
    results = {
        "1": _large_receipt_result(True, "1"),
        "2": _large_receipt_result(False, "2"),
    }
    fake = _BatchClient(results)
    monkeypatch.setattr(operations, "OpenIClient", lambda: fake)

    report = json.loads(
        operations.openi_task_batch(
            ["1", "2"], action="restart", confirm=True, wait_seconds=0,
        )
    )

    assert report["ok"] is False
    assert report["count"] == 2
    assert report["succeeded"] == 1
    assert report["failed"] == 1
    assert [item["task_id"] for item in report["results"]] == ["1", "2"]
    assert report["results"][0]["ok"] is True
    assert report["results"][1]["ok"] is False
    dumped = json.dumps(report, ensure_ascii=False)
    assert results["1"]["payload"]["blob"] not in dumped
    assert results["2"]["payload"]["blob"] not in dumped
    assert fake.calls == [("restart", "1", 0), ("restart", "2", 0)]
