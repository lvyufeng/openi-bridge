"""Verify task receipts and cleanup through the client and MCP entry points."""

import json
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from urllib.parse import quote_plus

import httpx
import pytest

from openi_bridge import autopoint, exec_on_card, task_leases
from openi_bridge.auth import Credentials
from openi_bridge.client import OpenIClient


CREATE = ("POST", "/api/v1/owner/example/ai_task/create")
CREATION_OPTIONS = ("GET", "/api/v1/ai_task/creation/required")
TASK_LIST = ("GET", "/api/v1/ai_task/my_list")
TASK_BRIEF = ("GET", "/api/v1/ai_task/brief")
STOP = ("POST", "/api/v1/ai_task/stop")
DELETE = ("POST", "/api/v1/ai_task/del")
TEMPLATE = {
    "RepoOwnerName": "owner",
    "RepoName": "example",
    "BranchName": "main",
    "ComputeSource": "GCU",
    "AccCardType": "T20",
    "AccCardsNum": 1,
    "ImageID": "fixture-image",
}
OPTIONS = {
    "default_branch": "main",
    "images": [{"image_id": "fixture-image"}],
    "specs": {
        "all": [{
            "id": 229,
            "compute_resource": "GCU",
            "acc_card_type": "T20",
            "acc_cards_num": 1,
            "unit_price": 1,
        }],
    },
}


@pytest.fixture
def platform(monkeypatch, isolated_task_leases):
    from openi_bridge import server

    with ExitStack() as stack:
        def make(responses):
            requests = []

            def handle(request):
                requests.append(request)
                response = responses[request.method, request.url.path]
                if callable(response):
                    response = response()
                if isinstance(response, httpx.Response):
                    return response
                return httpx.Response(200, json=response)

            client = OpenIClient.__new__(OpenIClient)
            client.creds = Credentials("https://openi.test", "fixture-token")
            client._http = stack.enter_context(httpx.Client(
                base_url="https://openi.test/api/v1",
                transport=httpx.MockTransport(handle),
            ))
            monkeypatch.setattr(server, "_client", lambda: nullcontext(client))
            return client, requests

        yield make


def _start_task(entry):
    from openi_bridge import server

    if entry == "raw":
        return json.loads(server.openi_start_task_raw(
            "owner/example", '{"display_job_name": "audit-task"}', dry_run=False,
        ))
    if entry == "template":
        return json.loads(server.openi_start_task_from_template(
            "template", display_job_name="audit-task", use_template_image=True,
        ))
    return json.loads(server.openi_start_task(
        "owner/example", 229, display_job_name="audit-task", compute_source="GCU",
        branch_name="main", image_id="fixture-image",
    ))


@pytest.mark.parametrize("entry", ["normal", "template", "raw"])
@pytest.mark.parametrize(("body", "error"), [
    ({"code": 99, "msg": "task rejected", "id": 42}, "task rejected"),
    ({"Code": "99", "Msg": "task rejected"}, "task rejected"),
    ({"code": 0, "data": {"status": "QUEUED"}}, "任务 ID"),
])
def test_creation_checks_business_code_and_task_id(platform, entry, body, error):
    _, requests = platform({
        CREATE: body,
        ("GET", "/api/v1/ai_task_template"): TEMPLATE,
        CREATION_OPTIONS: OPTIONS,
    })

    result = _start_task(entry)

    assert result["ok"] is False
    assert error in result["error"]
    assert sum(request.method == "POST" for request in requests) == 1


@pytest.mark.parametrize(("entry", "body", "id_key", "task_id"), [
    ("normal", {"code": 0, "data": {"id": 42}}, "id", 42),
    ("template", {"Code": "0", "Data": {"task_id": "42"}}, "task_id", "42"),
    ("raw", {"Id": 42}, "Id", 42),
])
def test_successful_creation_preserves_supported_id_fields(platform, entry, body, id_key, task_id):
    platform({
        CREATE: body,
        ("GET", "/api/v1/ai_task_template"): TEMPLATE,
        CREATION_OPTIONS: OPTIONS,
    })

    result = _start_task(entry)

    assert result["ok"] is True
    assert result[id_key] == task_id


@pytest.mark.parametrize("task_id", [0, True, " ", []])
def test_creation_rejects_unusable_ids(platform, task_id):
    platform({CREATE: {"id": task_id}})

    result = _start_task("raw")

    assert result["ok"] is False
    assert "任务 ID" in result["error"]


def _export_task(platform, kind, body):
    from openi_bridge import server

    platform({
        ("GET", "/api/v1/dataset"): {"id": "dataset-id"},
        ("GET", "/api/v1/user"): {"id": 12},
        ("POST", "/api/v1/ai_task/export2dataset"): body,
        ("POST", "/api/v1/ai_task/export2aimodel"): body,
    })
    if kind == "dataset":
        return json.loads(server.openi_task_export_to_dataset("42", "owner/example", ["model.bin"]))
    return json.loads(server.openi_task_export_to_model("42", "audit-model", ["model.bin"]))


@pytest.mark.parametrize(("kind", "body", "error"), [
    ("model", {"code": 4003, "msg": "Model English name already exists"}, "already exists"),
    ("dataset", {"Code": 99, "Msg": "export rejected", "id": "process"}, "export rejected"),
    ("model", {"code": 0, "data": {"id": "model-id"}}, "process_id"),
    ("dataset", {"code": 0, "data": {"id": " "}}, "process_id"),
    ("dataset", httpx.Response(200, text="<html>upstream error</html>"), "JSON"),
])
def test_export_checks_business_code_and_process_id(platform, kind, body, error):
    result = _export_task(platform, kind, body)

    assert result["ok"] is False
    assert error in result["error"]


@pytest.mark.parametrize(("kind", "body"), [
    ("dataset", {"code": 0, "data": {"id": "export-process"}}),
    ("dataset", {"code": 0, "data": "export-process"}),
    ("model", {"Code": 0, "Data": {"id": "model-id", "process_id": "export-process"}}),
])
def test_successful_export_preserves_process_id(platform, kind, body):
    result = _export_task(platform, kind, body)

    assert result["ok"] is True
    assert result["process_id"] == "export-process"


def test_read_endpoint_keeps_its_loading_response(platform):
    loading = {"code": 99, "msg": "The service is loading, please try again later."}
    client, _ = platform({("GET", "/api/v1/ai_task/self_endpoint_url"): loading})

    assert client.self_endpoint_url("42") == loading


@pytest.mark.parametrize("malformed", [None, {"status": ["RUNNING"]}])
def test_run_on_card_cleans_up_after_malformed_status(platform, malformed):
    observations = iter([
        {"code": 0, "data": malformed},
        httpx.Response(502),
        {"status": "STOPPED"},
        {"status": "STOPPED"},
        {"status": "DELETED"},
    ])
    client, requests = platform({
        CREATE: {"id": 42},
        CREATION_OPTIONS: OPTIONS,
        ("GET", "/api/v1/ai_task/brief"): lambda: next(observations),
        ("GET", "/api/v1/ai_task/my_list"): {"tasks": [{"id": 42}], "total": 1},
        ("POST", "/api/v1/ai_task/stop"): {"code": 0},
        ("POST", "/api/v1/ai_task/del"): {"code": 0},
    })

    result = exec_on_card.run_on_card(client, "print(1)", repo="owner/example", compute_source="GCU")

    assert result["ok"] is False
    assert result["changed"] is True
    assert "任务状态" in result["error"]
    assert result["task"]["task_id"] == 42
    assert result["cleanup"]["deleted"] is True
    assert result["cleanup"]["status_read_errors"] == 1
    assert [request.url.path for request in requests if request.method == "POST"] == [
        CREATE[1], "/api/v1/ai_task/stop", "/api/v1/ai_task/del",
    ]


def test_run_on_card_cleans_up_when_status_wait_is_interrupted(monkeypatch, isolated_task_leases):
    actions = []

    def task_brief(task_id):
        raise KeyboardInterrupt

    def task_action_verified(action, task_id, **kwargs):
        actions.append((action, task_id))
        return {"ok": True, "status": "STOPPED" if action == "stop" else "DELETED"}

    client = SimpleNamespace(
        creds=Credentials("https://openi.test", "fixture-token"),
        creation_info=lambda *args: OPTIONS,
        create_task=lambda **kwargs: {"task_id": "42"},
        task_brief=task_brief,
        task_action_verified=task_action_verified,
    )

    with pytest.raises(KeyboardInterrupt):
        exec_on_card.run_on_card(client, "print(1)", repo="owner/example", compute_source="GCU")

    assert actions == [("stop", "42"), ("del", "42")]


def test_run_on_card_cleans_up_when_receipt_cannot_be_saved(platform, monkeypatch):
    observations = iter(["RUNNING", "STOPPED", "STOPPED", "DELETED"])
    client, requests = platform({
        CREATE: {"id": 42},
        CREATION_OPTIONS: OPTIONS,
        ("GET", "/api/v1/ai_task/brief"): lambda: {"status": next(observations)},
        ("GET", "/api/v1/ai_task/my_list"): {"tasks": [{"id": 42}], "total": 1},
        ("POST", "/api/v1/ai_task/stop"): {"code": 0},
        ("POST", "/api/v1/ai_task/del"): {"code": 0},
    })

    def fail_to_save(lease, task_id):
        raise OSError("cannot write the local task receipt")

    monkeypatch.setattr(task_leases.TaskLease, "remember", fail_to_save)

    result = exec_on_card.run_on_card(
        client, "print(1)", repo="owner/example", compute_source="GCU",
    )

    assert result["ok"] is False
    assert result["changed"] is True
    assert result["task"]["task_id"] == 42
    assert result["cleanup"]["deleted"] is True
    assert [request.url.path for request in requests if request.method == "POST"] == [
        CREATE[1], "/api/v1/ai_task/stop", "/api/v1/ai_task/del",
    ]


@pytest.mark.parametrize(("keep", "delete_succeeds"), [(False, True), (False, False), (True, True)])
def test_run_on_card_only_reports_credentials_when_the_task_is_kept(platform, monkeypatch, keep, delete_succeeds):
    from openi_bridge import server

    token = "fixture+notebook&credential"
    debug_url = f"https://jupyter.test/proxy/lab?token={quote_plus(token)}"
    state = {"status": "RUNNING"}

    def stop():
        state["status"] = "STOPPED"
        return {"code": 0}

    def delete():
        if not delete_succeeds:
            return {"code": 99, "msg": f"cleanup rejected for {debug_url}"}
        state["status"] = "DELETED"
        return {"code": 0}

    platform({
        CREATE: {"id": 42}, CREATION_OPTIONS: OPTIONS, TASK_BRIEF: lambda: state.copy(),
        TASK_LIST: {"total": 1, "tasks": [{"id": 42}]}, STOP: stop, DELETE: delete,
    })
    console = SimpleNamespace(
        wait_ready=lambda _: {"ready": True},
        execute=lambda *_: {"ok": True, "stdout": "1\n", "error": None},
    )

    def open_console(base, credential):
        assert base == "https://jupyter.test/proxy"
        assert credential == token
        return nullcontext(console)

    monkeypatch.setattr(exec_on_card, "_wait_debug_url", lambda *_: debug_url)
    monkeypatch.setattr(exec_on_card, "JupyterConsole", open_console)

    raw_report = server.openi_run_on_card("print(1)", repo="owner/example", compute_source="GCU", keep=keep)
    report = json.loads(raw_report)

    assert report["jupyter_host"] == "https://jupyter.test/proxy"
    assert report["result"]["stdout"] == "1\n"
    assert report["ok"] is delete_succeeds
    if keep:
        assert report["debug_url"] == debug_url and report["kept_task_id"] == 42
    else:
        assert "debug_url" not in report
        assert token not in raw_report and quote_plus(token) not in raw_report
    if not delete_succeeds:
        assert report["action"] == "cleanup_failed"
        assert "cleanup rejected" in report["cleanup"]["delete_error"]


def _listed_task(task_id, name, owner="owner"):
    return {"task": {"id": task_id, "display_job_name": name}, "owner_name": owner, "repo_name": "example"}


@pytest.mark.parametrize(("entry", "receipt"), [
    ("run", None),
    ("claim", httpx.Response(502)),
    ("keep", {"code": 0, "data": {"status": "RUNNING"}}),
])
def test_automation_recovers_the_exact_created_task(platform, monkeypatch, entry, receipt):
    from openi_bridge import server

    created_names = []
    state = {"status": "RUNNING"}

    def create():
        name = json.loads(requests[-1].content)["display_job_name"]
        created_names.append(name)
        if entry != "keep":
            path, = task_leases.lease_directory(client.creds).glob("*.json")
            with path.open("rb") as handle:
                handle.seek(task_leases.RECEIPT_OFFSET)
                assert json.load(handle) == {"repo": "owner/example", "task_name": name}
        if receipt is None:
            raise httpx.ReadTimeout("creation response lost", request=requests[-1])
        return receipt

    def list_tasks():
        params = requests[-1].url.params
        name = created_names[-1]
        if "q" not in params:
            return {"total": 1, "tasks": [_listed_task(42, name)]}
        assert params["q"] == name
        page = int(params["page"])
        row = _listed_task(99, name, owner="other") if page == 1 else _listed_task(42, name)
        return {"total": 2, "page": page, "tasks": [row]}

    def set_status(status):
        state["status"] = status
        assert requests[-1].url.params["id"] == "42"
        return {"code": 0}

    monkeypatch.setattr(autopoint, "daily_status", lambda _: {
        "compute_reward_claimed": state["status"] == "DELETED",
    })
    console = SimpleNamespace(wait_ready=lambda _: {"ready": True}, execute=lambda *_: {"ok": True})
    monkeypatch.setattr(exec_on_card, "_wait_debug_url", lambda *_: "https://jupyter.test/lab")
    monkeypatch.setattr(exec_on_card, "JupyterConsole", lambda *args: nullcontext(console))
    client, requests = platform({
        CREATE: create, CREATION_OPTIONS: OPTIONS, TASK_LIST: list_tasks,
        TASK_BRIEF: lambda: state.copy(), STOP: lambda: set_status("STOPPED"),
        DELETE: lambda: set_status("DELETED"),
    })

    if entry == "claim":
        report = json.loads(server.openi_claim_daily_points(repo="owner/example", compute_source="GCU"))
        assert report["action"] == "claimed"
        assert report["creation_recovered"] is True
        assert report["task_id"] == 42
    else:
        report = json.loads(server.openi_run_on_card(
            "print(1)", repo="owner/example", compute_source="GCU", keep=entry == "keep",
        ))
        assert report["task"]["creation_recovered"] is True
        assert report["task"]["task_id"] == 42
    assert report["ok"] is True
    assert report["changed"] is True
    posts = [request.url.path for request in requests if request.method == "POST"]
    if entry == "keep":
        assert report["kept_task_id"] == 42
        assert posts == [CREATE[1]]
    else:
        assert report["cleanup"]["deleted"] is True
        assert posts == [CREATE[1], STOP[1], DELETE[1]]
    assert autopoint.reap_leftovers(client) == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_reap_recovers_pending_creation_when_task_becomes_identifiable(platform, monkeypatch, ambiguous):
    from openi_bridge import server

    monkeypatch.setattr(autopoint, "CREATE_LOOKUP_INTERVAL", 0)
    state = {"visible": False, "status": "RUNNING"}
    created_names = []

    def create():
        created_names.append(json.loads(requests[-1].content)["display_job_name"])
        raise httpx.ReadTimeout("creation response lost", request=requests[-1])

    def list_tasks():
        name = created_names[-1]
        if state["visible"]:
            rows = [_listed_task(42, name)]
        elif ambiguous:
            rows = [_listed_task(42, name), _listed_task(43, name)]
        else:
            rows = []
        return {"total": len(rows), "tasks": rows}

    def set_status(status):
        assert requests[-1].url.params["id"] == "42"
        state["status"] = status
        return {"code": 0}

    client, requests = platform({
        CREATE: create, CREATION_OPTIONS: OPTIONS, TASK_LIST: list_tasks,
        TASK_BRIEF: lambda: {"status": state["status"]}, STOP: lambda: set_status("STOPPED"),
        DELETE: lambda: set_status("DELETED"),
    })
    report = json.loads(server.openi_run_on_card("print(1)", repo="owner/example", compute_source="GCU"))

    assert report["ok"] is False
    assert report["changed"] is None
    assert report["creation_unconfirmed"] is True
    assert report["task_name"] == created_names[0]
    path, = task_leases.lease_directory(client.creds).glob("*.json")
    pending, = autopoint.reap_leftovers(client)
    assert pending["task_name"] == created_names[0] and pending["deleted"] is False
    assert [request.url.path for request in requests if request.method == "POST"] == [CREATE[1]]
    assert path.exists()

    # A writer interrupted while adding the ID must leave the intent usable.
    with path.open("ab") as handle:
        handle.write(b'{"task_id":')
    state["visible"] = True
    monkeypatch.setattr(autopoint, "daily_status", lambda _: {"day": "today", "compute_reward_claimed": True})

    later = json.loads(server.openi_claim_daily_points(repo="owner/example", compute_source="GCU"))
    recovered, = later["reaped"]

    assert later["action"] == "skip" and later["changed"] is True
    assert recovered["task_id"] == 42 and recovered["deleted"] is True
    assert [request.url.path for request in requests if request.method == "POST"] == [CREATE[1], STOP[1], DELETE[1]]
    assert not path.exists()


def test_rejected_create_clears_the_intent_without_lookup(platform):
    from openi_bridge import server

    client, requests = platform({CREATE: {"code": 99, "msg": "rejected"}, CREATION_OPTIONS: OPTIONS})
    for _ in range(2):
        report = json.loads(server.openi_run_on_card("print(1)", repo="owner/example", compute_source="GCU"))
        assert report["ok"] is False and report["changed"] is False
        assert "rejected" in report["error"]
    names = {json.loads(request.content)["display_job_name"] for request in requests if request.method == "POST"}
    assert len(names) == 2
    assert autopoint.reap_leftovers(client) == []


def test_preflight_timeout_is_not_reported_as_an_uncertain_create(platform):
    from openi_bridge import server

    def creation_options():
        if len(requests) == 1:
            return OPTIONS
        raise httpx.ReadTimeout("creation options timed out", request=requests[-1])

    client, requests = platform({CREATION_OPTIONS: creation_options})

    report = json.loads(server.openi_run_on_card("print(1)", repo="owner/example", compute_source="GCU"))

    assert report["ok"] is False and report["changed"] is False
    assert all(request.method == "GET" for request in requests)
    assert autopoint.reap_leftovers(client) == []
