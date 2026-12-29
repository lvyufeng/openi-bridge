import json
from unittest.mock import MagicMock, call

import pytest

from openi_bridge import watch
from openi_bridge.client import OpenIError


@pytest.fixture
def client(monkeypatch):
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.creds.token = "synthetic-key"
    fake.task_brief.return_value = {"phase": "RUNNING"}
    monkeypatch.setattr(watch, "OpenIClient", lambda: fake)
    return fake


def test_follow_rolling_window_reconnect_and_rotation(client):
    client.task_log.side_effect = [
        {"content": "a\na\nb\n"}, OpenIError("offline", status_code=503),
        {"content": "a\nb\nc\n"}, {"content": "a\nb\nc\n"}, {"content": "new file\n"},
    ]
    first = json.loads(watch.openi_task_follow("42"))
    assert first["lines"] == ["a", "a", "b"]
    lost = json.loads(watch.openi_task_follow(42, first["cursor"]))
    assert not lost["ok"] and lost["retryable"] and lost["cursor"] == first["cursor"]
    second = json.loads(watch.openi_task_follow(42, lost["cursor"]))
    assert second["lines"] == ["c"] and not second["gap_possible"]
    assert not json.loads(watch.openi_task_follow(42, second["cursor"]))["lines"]
    rotated = json.loads(watch.openi_task_follow(42, second["cursor"]))
    assert rotated["gap_possible"] and rotated["lines"] == ["new file"]


def test_follow_server_offset_and_final_page(client):
    client.task_log.return_value = {"content": "synthetic-key\nlast", "end_line": 12}
    client.task_brief.return_value = {"task": {"phase": "SUCCEEDED"}}
    report = json.loads(watch.openi_task_follow(2, cursor="10", node_id="1", file_name="run.log"))
    assert report["terminal"] and report["lines"] == ["[redacted]", "last"]
    assert report["cursor"] == 12
    client.task_log.assert_called_once_with(2, lines=100, order="asc", base_line=10,
                                             node_id="1", file_name="run.log")
    with pytest.raises(ValueError):
        watch.openi_task_follow(2, "invalid")


def test_guard_waits_for_metrics_and_stops_once(client, monkeypatch):
    client.task.side_effect = [
        {"task": {"phase": "WAITING"}},
        {"task": {"phase": "RUNNING", "cost": {"amount": "0.30", "status": "accumulating"}}},
    ]
    client.task_action_verified.return_value = {"ok": True, "status": "STOPPED"}
    monkeypatch.setattr(watch.time, "sleep", lambda _: None)
    report = json.loads(watch.openi_task_guard(3, budget=0.3, confirm=True, timeout=5))
    assert report["ok"] and report["stopped"] and report["triggered"] == ["points"]
    client.task_action_verified.assert_called_once_with("stop", 3)


@pytest.mark.parametrize("duration", ["01:00:00", "1小时", "1h0m0s"])
def test_guard_time_preview_and_action(client, duration):
    client.task.return_value = {"task": {"phase": "RUNNING", "formatted_duration": duration}}
    preview = json.loads(watch.openi_task_guard(7, max_hours=1))
    assert preview["triggered"] == ["duration_seconds"] and preview["dry_run"]
    client.task_action_verified.assert_not_called()
    client.task_action_verified.return_value = {"ok": False, "status_at_timeout": "RUNNING"}
    action = json.loads(watch.openi_task_guard(7, budget=10, max_hours=1, confirm=True))
    assert not action["ok"] and not action["stopped"]
    client.task_action_verified.assert_called_once_with("stop", 7)


def test_guard_no_write_for_unknown_cost_terminal_or_invalid_input(client):
    for args in ({}, {"budget": 0}, {"max_hours": -3}, {"budget": float("nan")}):
        with pytest.raises(ValueError):
            watch.openi_task_guard(2, confirm=True, **args)
    client.task.return_value = {"phase": "RUNNING", "cost": {"status": "unavailable", "amount": 20}}
    assert not json.loads(watch.openi_task_guard(2, budget=1, confirm=True))["ok"]
    client.task.return_value = {"phase": "STOPPED", "cost": {"amount": 20}}
    assert json.loads(watch.openi_task_guard(2, budget=1, confirm=True))["terminal"]
    client.task_action_verified.assert_not_called()


def test_comparison_with_partial_data(client):
    client.task.side_effect = [
        {"task": {"phase": "SUCCEEDED", "repo_commit_id": "a", "spec": {"id": 7},
                  "cost": {"amount": 3}, "duration_seconds": 32}},
        {"task": {"phase": "FAILED", "repo_commit_id": "b", "spec_id": 7}},
        OpenIError("missing"),
    ]
    client.task_loss.side_effect = [[{"loss": 0.2}, {"loss": 0.5}], OpenIError("unavailable")]
    report = json.loads(watch.openi_task_compare([1, "2", 3]))
    assert report["partial"] and not report["ok"]
    assert report["differences"] == {"repo_commit_id": {"1": "a", "2": "b"}}
    assert report["tasks"][0]["loss"] == {"last": 0.5, "min": 0.2, "samples": 2}
    assert report["tasks"][0]["points"] == 3 and report["tasks"][0]["duration_seconds"] == 32
    assert client.task.call_args_list == [call(1), call(2), call(3)]
    with pytest.raises(ValueError):
        watch.openi_task_compare([1, "01"])
