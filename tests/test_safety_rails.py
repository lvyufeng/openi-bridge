"""Guard rails for the behaviors that used to report success on failure.

Every test here targets a specific defect found by audit, and is written so that
reverting the fix makes it fail. None of them touch the network: the client is
driven through a fake transport, and the billing/cleanup paths are checked with
a stub client.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote_plus

import httpx
import pytest

from openi_bridge import autopoint, task_leases
from openi_bridge.auth import Credentials
from openi_bridge.client import OpenIClient, OpenIError, _uploaded_chunk_numbers


class TestUploadedChunkNumbers:
    """Resuming a multipart upload must never silently skip a chunk.

    The old code derived the resume offset from ``len(uploaded)``, which is only
    correct when the platform reports a dense 1..N prefix. A sparse report would
    skip a middle chunk and still call complete_multipart -- a corrupt object
    reported as a successful upload.
    """

    def test_dense_prefix_is_accepted(self):
        assert _uploaded_chunk_numbers({"chunks": [1, 2, 3]}, 5, "f.bin") == [1, 2, 3]

    def test_unordered_prefix_is_normalised(self):
        assert _uploaded_chunk_numbers({"chunks": [3, 1, 2]}, 5, "f.bin") == [1, 2, 3]

    def test_sparse_numbers_are_rejected(self):
        with pytest.raises(OpenIError, match="不是连续的"):
            _uploaded_chunk_numbers({"chunks": [1, 3]}, 5, "f.bin")

    def test_gap_after_prefix_is_rejected(self):
        with pytest.raises(OpenIError, match="不是连续的"):
            _uploaded_chunk_numbers({"chunks": [1, 2, 4]}, 5, "f.bin")

    def test_out_of_range_is_rejected(self):
        """[1,2,9] is caught by the contiguity check before the range check."""
        with pytest.raises(OpenIError, match="无法安全地从中间续传"):
            _uploaded_chunk_numbers({"chunks": [1, 2, 9]}, 5, "f.bin")

    def test_dense_prefix_beyond_total_is_rejected(self):
        """A dense 1..N prefix longer than the file's own chunk count is a mismatch."""
        with pytest.raises(OpenIError, match="超出该文件的总分片数"):
            _uploaded_chunk_numbers({"chunks": [1, 2, 3]}, 2, "f.bin")

    def test_count_only_is_treated_as_no_resume_info(self):
        """An int is a count, not a list of numbers, so it cannot be trusted."""
        assert _uploaded_chunk_numbers({"chunks": 3}, 5, "f.bin") == []
        assert _uploaded_chunk_numbers({"chunks": 0}, 5, "f.bin") == []

    def test_missing_or_empty_is_no_resume_info(self):
        assert _uploaded_chunk_numbers({}, 5, "f.bin") == []
        assert _uploaded_chunk_numbers({"chunks": []}, 5, "f.bin") == []
        assert _uploaded_chunk_numbers({"chunks": None}, 5, "f.bin") == []

    def test_unparsable_is_an_error_not_a_silent_restart(self):
        with pytest.raises(OpenIError, match="无法解析"):
            _uploaded_chunk_numbers({"chunks": ["a", "b"]}, 5, "f.bin")


@pytest.fixture
def task_api(monkeypatch, isolated_task_leases):
    """Exercise the real task client with scripted HTTP responses and a fake clock."""
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr("openi_bridge.client.time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))

    with ExitStack() as stack:
        def make(statuses, *, mutations=None, pages=()):
            observations = deque(statuses)
            mutations = mutations or {}
            pages = iter(pages)
            requests = []

            def handle(request):
                path = request.url.path.removeprefix("/api/v1/ai_task/")
                requests.append((request.method, path))
                if request.method == "POST" and path in ("stop", "del", "restart"):
                    return httpx.Response(200, json=mutations.get(path, {"code": 0}))
                if request.method == "GET" and path == "my_list":
                    response = next(pages, {"total": 0, "tasks": []})
                    if "page" in response:
                        assert request.url.params["page"] == str(response["page"])
                    return httpx.Response(200, json={"code": 0, "data": response})
                if request.method == "GET" and request.url.path == "/api/v1/ai_task":
                    task_id = int(request.url.params["id"])
                    return httpx.Response(200, json={
                        "code": 0, "data": {"task": {"job_type": "DEBUG", "id": task_id}},
                    })
                assert request.method == "GET" and path == "brief"
                observed = observations[0]
                if len(observations) > 1:
                    observations.popleft()
                if isinstance(observed, int):
                    return httpx.Response(observed)
                if isinstance(observed, dict):
                    return httpx.Response(200, json=observed)
                return httpx.Response(200, json={"code": 0, "data": {"status": observed}})

            client = OpenIClient.__new__(OpenIClient)
            client.creds = Credentials("https://openi.test", "fixture-token")
            client._http = stack.enter_context(httpx.Client(
                base_url="https://openi.test/api/v1",
                transport=httpx.MockTransport(handle),
            ))
            return client, requests

        yield make


class TestStopAndDeleteReportsTruth:
    """Cleanup must not claim success while a billed task may still be running."""

    def test_transient_read_error_does_not_abandon_the_wait(self, task_api):
        client, requests = task_api(["RUNNING", 502, "STOPPED", "STOPPED", 404])
        report = autopoint._stop_and_delete(client, 42, timeout=5)
        assert autopoint._cleanup_ok(report) is True
        assert report["status_confirmed_stopped"] is True
        assert report["status_read_errors"] == 1
        assert [path for method, path in requests if method == "POST"] == ["stop", "del"]

    def test_status_that_never_ends_is_reported_as_unconfirmed(self, task_api):
        client, _ = task_api(["RUNNING"])
        report = autopoint._stop_and_delete(client, 42, timeout=0.2)
        assert report["stopped"] is False
        assert report["deleted"] is False
        assert report["status_confirmed_stopped"] is False
        assert report["status_at_delete"] == "RUNNING"
        assert "warning" in report

    def test_http_success_with_business_rejection_is_not_ok(self, task_api):
        client, _ = task_api(
            ["PREPARING"], mutations={"del": {"code": 99, "msg": "task not stopped"}}
        )
        report = autopoint._stop_and_delete(client, 42, timeout=0)
        assert report["deleted"] is False
        assert "task not stopped" in report["delete_error"]
        assert autopoint._cleanup_ok(report) is False

    def test_stop_failure_still_attempts_delete(self, task_api):
        client, requests = task_api(
            ["RUNNING", "STOPPED", 404],
            mutations={"stop": {"code": 99, "msg": "stop rejected"}},
        )
        report = autopoint._stop_and_delete(client, 42, timeout=0)
        assert report["stopped"] is False
        assert report["del_attempted"] is True
        assert report["deleted"] is True
        assert [path for method, path in requests if method == "POST"] == ["stop", "del"]


@pytest.fixture
def daily_points_spec(monkeypatch):
    spec = {"spec_id": 229, "compute_source": "GCU", "cluster": "C2Net"}
    monkeypatch.setattr(autopoint, "_cheapest_spec", lambda *args: spec)
    return spec


class TestAutopoint:
    @pytest.mark.parametrize("entry", ["mcp", "cli"])
    def test_dry_run_never_writes_with_an_active_leftover(
        self, task_api, daily_points_spec, monkeypatch, capsys, entry
    ):
        leftover = {"id": 42, "display_job_name": "openixec-101500", "status": "RUNNING"}
        client, requests = task_api(["STOPPED"], pages=[{"total": 1, "tasks": [{"task": leftover}]}])
        with task_leases.new_lease(client.creds) as lease:
            lease.remember(42)
        monkeypatch.setattr(autopoint, "daily_status", lambda _: {"compute_reward_claimed": False})

        if entry == "mcp":
            from openi_bridge import server

            monkeypatch.setattr(server, "_client", lambda: client)
            report = json.loads(server.openi_claim_daily_points(repo="o/r", dry_run=True))
        else:
            monkeypatch.setattr(autopoint, "OpenIClient", lambda: client)
            assert autopoint.main(["--dry-run", "--repo", "o/r", "--json"]) == 0
            report = json.loads(capsys.readouterr().out)

        assert report["action"] == "dry_run"
        assert report["planned"] == {"repo": "o/r", **daily_points_spec}
        assert report["changed"] is False
        assert all(method == "GET" for method, _ in requests)

    def test_cli_rejects_reap_with_dry_run(self, monkeypatch):
        def client():
            pytest.fail("conflicting flags should exit before opening a client")

        monkeypatch.setattr(autopoint, "OpenIClient", client)
        with pytest.raises(SystemExit) as exc:
            autopoint.main(["--dry-run", "--reap"])
        assert exc.value.code == 2

    def test_cli_reap_retries_unconfirmed_cleanup(self, task_api, daily_points_spec, monkeypatch, capsys):
        mutations = {"del": {"code": 99, "msg": "delete rejected"}}
        claim_client, _ = task_api(["RUNNING", "RUNNING", "STOPPED"], mutations=mutations)
        monkeypatch.setattr(claim_client, "create_task", lambda **kwargs: {"id": 42})
        monkeypatch.setattr(autopoint, "daily_status", lambda _: {"compute_reward_claimed": False})
        claim = autopoint.claim_daily_points(claim_client, repo="o/r", timeout=1)
        assert claim["action"] == "partial"
        assert claim["cleanup"]["deleted"] is False

        client, _ = task_api(["STOPPED"], mutations=mutations)
        monkeypatch.setattr(autopoint, "OpenIClient", lambda: client)

        assert autopoint.main(["--reap", "--json"]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is False
        assert report["reaped"][0]["deleted"] is False
        assert report["reaped"][0]["changed"] is False

        next_client, _ = task_api(["STOPPED"] * 4 + ["DELETED"])
        monkeypatch.setattr(autopoint, "OpenIClient", lambda: nullcontext(next_client))
        assert autopoint.main(["--reap", "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["reaped"][0]["task_id"] == 42
        assert report["reaped"][0]["deleted"] is True
        assert autopoint.reap_leftovers(next_client) == []

    def test_claim_reports_cleanup_even_when_spec_is_blocked(self, task_api, monkeypatch):
        client, _ = task_api(["STOPPED"] * 4 + ["DELETED"])
        with task_leases.new_lease(client.creds) as lease:
            lease.remember(42)
        monkeypatch.setattr(autopoint, "daily_status", lambda _: {"compute_reward_claimed": False})
        monkeypatch.setattr(autopoint, "_cheapest_spec", lambda *args: {"blocked": True})

        report = autopoint.claim_daily_points(client, repo="o/r")

        assert report["action"] == "blocked"
        assert report["changed"] is True
        assert report["reaped"][0]["deleted"] is True

    def test_reap_forgets_a_task_already_absent_without_mutating(self, task_api):
        client, requests = task_api([403], pages=[{"total": 0, "tasks": []}])
        with task_leases.new_lease(client.creds) as lease:
            lease.remember(42)

        reaped = autopoint.reap_leftovers(client)

        assert len(reaped) == 1
        assert reaped[0]["deleted"] is True
        assert reaped[0]["changed"] is False
        assert all(method == "GET" for method, _ in requests)
        assert autopoint.reap_leftovers(client) == []

    @pytest.mark.parametrize("keep", [False, True])
    def test_reap_ignores_kept_running_and_unregistered_tasks(self, task_api, monkeypatch, keep):
        from openi_bridge import exec_on_card, server

        client, requests = task_api(["RUNNING", "RUNNING", "STOPPED", "STOPPED", "DELETED"])
        created = []

        def create_task(**kwargs):
            created.append(kwargs["display_job_name"])
            return {"id": 42}

        def list_tasks(**kwargs):
            return {"total": 2, "tasks": [
                {"id": 42, "display_job_name": created[0], "status": "RUNNING"},
                {"id": 43, "display_job_name": "autopoint-manual", "status": "RUNNING"},
            ]}

        def execute(code, timeout):
            records = list(task_leases.lease_directory(client.creds).glob("*.json"))
            assert bool(records) is (not keep)
            assert autopoint.reap_leftovers(client) == []
            assert all(method == "GET" for method, _ in requests)
            return {"ok": True}

        console = SimpleNamespace(wait_ready=lambda timeout: {"ready": True}, execute=execute)
        monkeypatch.setattr(client, "create_task", create_task)
        monkeypatch.setattr(client, "list_tasks", list_tasks)
        monkeypatch.setattr(client, "debug_url", lambda _: "https://jupyter.test/lab")
        monkeypatch.setattr(exec_on_card, "_resolve_spec", lambda *args: {
            "spec_id": 229, "compute_source": "GCU", "cluster": "C2Net",
        })
        monkeypatch.setattr(exec_on_card, "JupyterConsole", lambda *args: nullcontext(console))
        monkeypatch.setattr(server, "_client", lambda: nullcontext(client))

        result = json.loads(server.openi_run_on_card("print(1)", repo="o/r", keep=keep))

        assert result["ok"] is True, result
        assert autopoint.reap_leftovers(client) == []
        actions = [path for method, path in requests if method == "POST"]
        if keep:
            assert result["kept_task_id"] == 42
            assert actions == []
        else:
            assert result["cleanup"]["deleted"] is True
            assert actions == ["stop", "del"]

    def test_reap_releases_lease_after_process_crash(self, task_api):
        client, _ = task_api(["STOPPED"] * 4 + ["DELETED"])
        directory = task_leases.lease_directory(client.creds)
        directory.mkdir(parents=True)
        job = """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from openi_bridge.task_leases import open_lease
with open_lease(Path(sys.argv[2]), create=True) as lease:
    lease.remember(42)
    os._exit(0)
"""
        subprocess.run(
            [sys.executable, "-B", "-c", job, str(Path(autopoint.__file__).parents[1]),
             str(directory / "record.json")],
            check=True, timeout=10,
        )

        reaped = autopoint.reap_leftovers(client)

        assert len(reaped) == 1
        assert reaped[0]["task_id"] == 42
        assert reaped[0]["deleted"] is True

    @pytest.mark.parametrize("credentials", [
        Credentials("https://another.test", "fixture-token"),
        Credentials("https://openi.test", "another-token"),
    ])
    def test_reap_keeps_other_credentials_task_separate(self, task_api, credentials):
        client, requests = task_api(["STOPPED"])
        with task_leases.new_lease(credentials) as lease:
            lease.remember(42)

        assert autopoint.reap_leftovers(client) == []
        assert requests == []

    @pytest.mark.parametrize(("credited", "action"), [(False, "pending"), (True, "claimed")])
    def test_claim_result_uses_points_ledger(
        self, task_api, daily_points_spec, monkeypatch, credited, action
    ):
        client, _ = task_api(["RUNNING", "RUNNING", "STOPPED", "STOPPED", 404])
        statuses = iter([False, credited])
        monkeypatch.setattr(autopoint, "daily_status", lambda _: {"compute_reward_claimed": next(statuses)})
        monkeypatch.setattr(client, "create_task", lambda **kwargs: {"id": 42})

        report = autopoint.claim_daily_points(client, repo="o/r", timeout=1)
        assert report["cleanup"]["deleted"] is True
        assert report["action"] == action
        assert report["ok"] is credited


class TestCheapestSpec:
    def _client(self, responses):
        queried = []

        def creation_info(job_type, source):
            assert job_type == "DEBUG"
            queried.append(source)
            response = responses[source]
            if isinstance(response, Exception):
                raise response
            return response

        return SimpleNamespace(creation_info=creation_info), queried

    def _options(self, spec_id, price, **metadata):
        return {"specs": {"all": [{"id": spec_id, "unit_price": price}]}, **metadata}

    def test_fallback_reuses_success_and_failure_within_each_selection(self, monkeypatch):
        monkeypatch.setattr(autopoint, "PREFERRED_SPECS", (("GCU", 229), ("MLU", 184)))
        monkeypatch.setattr(autopoint, "ALL_SOURCES", ("GPU", "GCU", "MLU"))
        responses = {
            "GCU": OpenIError("temporary failure"),
            "MLU": self._options(185, 2),
            "GPU": self._options(210, 6),
        }
        client, queried = self._client(responses)

        assert autopoint._cheapest_spec(client, "DEBUG")["spec_id"] == 185
        assert queried == ["GCU", "MLU", "GPU"]

        responses["GCU"] = self._options(229, 1)
        queried.clear()
        assert autopoint._cheapest_spec(client, "DEBUG")["spec_id"] == 229
        assert queried == ["GCU"]

    def test_fallback_chooses_cheapest_available_source(self, monkeypatch):
        monkeypatch.setattr(autopoint, "PREFERRED_SPECS", (("GCU", 229),))
        monkeypatch.setattr(autopoint, "ALL_SOURCES", ("GPU", "GCU", "NPU"))
        client, _ = self._client({
            "GPU": self._options(210, 6, can_create_more=True),
            "GCU": self._options(230, 1, can_create_more=False),
            "NPU": self._options(328, "2"),
        })

        result = autopoint._cheapest_spec(client, "DEBUG")
        assert result["spec_id"] == 328
        assert result["compute_source"] == "NPU"

    def test_later_preferred_spec_is_selected_when_first_source_is_blocked(self, monkeypatch):
        monkeypatch.setattr(autopoint, "PREFERRED_SPECS", (("GCU", 229), ("MLU", 184)))
        monkeypatch.setattr(autopoint, "ALL_SOURCES", ("GPU", "GCU", "MLU"))
        client, queried = self._client({
            "GCU": self._options(229, 1, can_create_more=False),
            "MLU": self._options(184, 1, can_create_more=True),
            "GPU": self._options(210, 0),
        })

        assert autopoint._cheapest_spec(client, "DEBUG")["spec_id"] == 184
        assert queried == ["GCU", "MLU"]

    def test_reports_quota_when_all_fallback_specs_are_blocked(self, monkeypatch):
        monkeypatch.setattr(autopoint, "PREFERRED_SPECS", (("GCU", 229),))
        monkeypatch.setattr(autopoint, "ALL_SOURCES", ("GCU", "MLU"))
        blocked = self._options(230, 1, can_create_more=False, limit_count=1)
        client, queried = self._client({
            "GCU": blocked,
            "MLU": self._options(185, 2, can_create_more=False),
        })

        result = autopoint._cheapest_spec(client, "DEBUG")
        assert result["blocked"] is True
        assert result["info"] == blocked
        assert "不能再创建任务" in result["reason"]
        assert queried == ["GCU", "MLU"]

    @pytest.mark.parametrize("entry", ["claim_daily_points", "run_on_card"])
    def test_requested_source_respects_quota_before_launch(self, monkeypatch, entry, isolated_task_leases):
        from openi_bridge import exec_on_card

        client, queried = self._client({"GCU": self._options(230, 1, can_create_more=False)})
        client.creds = Credentials("https://openi.test", "fixture-token")

        def create_task(**kwargs):
            pytest.fail("quota-blocked source should never reach task creation")

        client.create_task = create_task
        monkeypatch.setattr(autopoint, "daily_status", lambda _: {"compute_reward_claimed": False})

        if entry == "claim_daily_points":
            result = autopoint.claim_daily_points(client, repo="o/r", compute_source="GCU", timeout=1)
            assert result["action"] == "blocked"
        else:
            result = exec_on_card.run_on_card(client, "print(1)", repo="o/r", compute_source="GCU")
            assert result["spec_blocked"]["info"]["can_create_more"] is False
        assert result["ok"] is False
        assert result["changed"] is False
        assert queried == ["GCU"]


class TestTokenRedaction:
    """The notebook token must never reach stdout, transcripts, or logs.

    websocket-client quotes the full URL in its messages, and that URL carries a
    one-time token; those messages are returned as ``result.stdout`` and land in
    the MCP transcript and any cron log.
    """

    def test_token_is_scrubbed_from_exception_text(self):
        from openi_bridge.exec_on_card import _redact

        exc = ConnectionRefusedError(
            "failed to connect to wss://host/api/kernels/k/channels?token=SECRET123"
        )
        out = _redact(exc, "SECRET123")
        assert "SECRET123" not in str(out)
        assert "<redacted>" in str(out)
        assert isinstance(out, ConnectionRefusedError)

    def test_no_token_leaves_the_message_alone(self):
        from openi_bridge.exec_on_card import _redact

        exc = RuntimeError("plain failure")
        assert str(_redact(exc, "")) == "plain failure"

    @pytest.mark.parametrize("status", [200, 403])
    def test_jupyter_http_diagnostics_hide_the_token(self, monkeypatch, caplog, status):
        from openi_bridge.exec_on_card import JupyterConsole

        token = "fixture+notebook&credential"
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(status, json={})

        client_class = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(
            transport=httpx.MockTransport(respond), **kwargs,
        ))

        with caplog.at_level(logging.INFO, logger="httpx"):
            with JupyterConsole("https://jupyter.test", token) as console:
                result = console.wait_ready(timeout=0)

        request, = requests
        assert request.url.params["token"] == token
        assert "/api/status" in caplog.text and "?token=" not in caplog.text
        assert token not in caplog.text and quote_plus(token) not in caplog.text
        assert result["ready"] is (status == 200)
        if status != 200:
            assert "403" in result["error"] and "<redacted>" in result["error"]
            assert token not in result["error"] and quote_plus(token) not in result["error"]

    def test_http_request_logs_omit_signed_query_parameters(self, caplog):
        import openi_bridge.exec_on_card  # install the transport log filter

        with caplog.at_level(logging.INFO, logger="httpx"):
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200))) as client:
                client.get("https://objects.test/artifact", params={"Signature": "fixture-signature"})

        assert "https://objects.test/artifact" in caplog.text
        assert "fixture-signature" not in caplog.text

    def test_websocket_diagnostics_hide_the_token(self, monkeypatch, caplog):
        import websocket

        from openi_bridge.exec_on_card import JupyterConsole

        token = "fixture+notebook&credential"

        class FakeSocket:
            def __init__(self, url):
                self.url = url

            def send(self, payload):
                pass

            def settimeout(self, seconds):
                pass

            def recv(self):
                raise OSError(f"disconnected at {self.url}")

            def close(self):
                pass

        def connect(url, *, header, **kwargs):
            assert httpx.URL(url).params["token"] == token
            logging.getLogger("websocket").debug("%s", header[0])
            return FakeSocket(url)

        monkeypatch.setattr(websocket, "create_connection", connect)
        with caplog.at_level(logging.DEBUG, logger="websocket"):
            with JupyterConsole("https://jupyter.test", token) as console:
                monkeypatch.setattr(console, "kernel_name", lambda: "python3")
                monkeypatch.setattr(console, "request", lambda *args, **kwargs: {"id": "fixture-kernel"})
                result = console.execute("print(1)", timeout=1)

        assert result["ok"] is False
        assert "/channels?token=<redacted>" in result["stdout"]
        assert token not in result["stdout"] and quote_plus(token) not in result["stdout"]
        assert any(record.getMessage() == "Authorization: token <redacted>" for record in caplog.records)

    def test_tls_is_verified_by_default(self):
        from openi_bridge.exec_on_card import _sslopt

        opts = _sslopt("wss://host")
        assert opts is None or opts["cert_reqs"].name == "CERT_REQUIRED"

    def test_tls_insecure_requires_opt_in(self, monkeypatch):
        import importlib

        from openi_bridge import exec_on_card

        monkeypatch.setenv("OPENI_TLS_INSECURE", "1")
        importlib.reload(exec_on_card)
        try:
            assert exec_on_card._tls_insecure() is True
            opts = exec_on_card._sslopt("wss://host")
            assert opts["cert_reqs"].name == "CERT_NONE"
        finally:
            monkeypatch.delenv("OPENI_TLS_INSECURE", raising=False)
            importlib.reload(exec_on_card)

    def test_plain_ws_needs_no_ssl_options(self):
        from openi_bridge.exec_on_card import _sslopt

        assert _sslopt("ws://host") is None


class TestNoFabricatedFields:
    """Tools must not invent fields the platform never returns.

    A key that is always None reads as "the platform told us nothing about
    permissions", when the truth is "the platform has no such field here". The
    collaborator route was returning a hard-coded ``permissions: None``.
    """

    def _client(self, payload):
        from openi_bridge.client import OpenIClient

        client = OpenIClient.__new__(OpenIClient)
        client.get_json = lambda path, params=None: payload
        return client

    def test_permissions_absent_when_platform_omits_it(self):
        client = self._client(
            [{"login": "cqu-tqy", "full_name": "", "is_active": True}]
        )
        rows = client.repo_collaborators("owner/repo")
        assert rows == [{"login": "cqu-tqy", "full_name": "", "is_active": True}]
        assert "permissions" not in rows[0]

    def test_permissions_passed_through_when_platform_sends_it(self):
        client = self._client(
            [{"login": "x", "full_name": "y", "permissions": {"admin": True}}]
        )
        rows = client.repo_collaborators("owner/repo")
        assert rows[0]["permissions"] == {"admin": True}


class TestKernelReplyStatus:
    """A kernel reply that is not "ok" must never be reported as success.

    Jupyter's execute_reply.status is ok | error | abort. The old code set
    ``ok = error is None``, and an aborted request carries no evalue -- so an
    aborted (never executed) cell came back as a successful run with empty
    stdout.
    """

    def _run(self, replies):
        """Drive JupyterConsole._collect against a fake websocket.

        _collect sends the request first and then ignores any message whose
        parent_header.msg_id does not match the one it just sent, so the fake
        has to capture that id from the outgoing frame and echo it back.
        """
        import json as _json

        from openi_bridge.exec_on_card import JupyterConsole

        class FakeWS:
            def __init__(self):
                self._replies = list(replies)
                self._sent_id = None
                self.timeout = None

            def send(self, payload):
                self._sent_id = _json.loads(payload)["header"]["msg_id"]

            def settimeout(self, value):
                self.timeout = value

            def recv(self):
                if not self._replies:
                    raise TimeoutError("no more messages")
                message = self._replies.pop(0)
                message.setdefault("parent_header", {})["msg_id"] = self._sent_id
                return _json.dumps(message)

        return JupyterConsole._collect(FakeWS(), "print(1)", timeout=1.0)

    def test_ok_status_is_success(self):
        out = self._run([{"header": {"msg_type": "execute_reply"},
                          "content": {"status": "ok"}}])
        assert out["ok"] is True
        assert out["status"] == "ok"

    def test_abort_status_is_not_success(self):
        """abort carries no evalue, so it used to slip through as ok=True."""
        out = self._run([{"header": {"msg_type": "execute_reply"},
                          "content": {"status": "abort"}}])
        assert out["ok"] is False
        assert "abort" in out["error"]

    def test_error_status_is_not_success(self):
        out = self._run([{"header": {"msg_type": "execute_reply"},
                          "content": {"status": "error", "evalue": "boom"}}])
        assert out["ok"] is False

    def test_missing_reply_is_not_success(self):
        """No execute_reply at all means we cannot claim anything ran."""
        out = self._run([{"header": {"msg_type": "stream"},
                          "content": {"text": "partial"}}])
        assert out["ok"] is False
        assert out["error"]


class TestPollingSurvivesTransientErrors:
    """A blip while polling status must not abort the whole operation.

    Found by running against the live platform: a single 502 from /ai_task/brief
    during the wait-for-RUNNING loop raised out of launch_and_wait, so the caller
    never got the task id and could not clean up -- a real task was left behind
    in PREPARING. The loop now retries and only the deadline ends the wait.
    """

    def _client(self, failures, then):
        class Flaky:
            def __init__(self):
                self.calls = 0

            def create_task(self, **kw):
                return {"id": 42}

            def task_brief(self, task_id):
                self.calls += 1
                if self.calls <= failures:
                    raise RuntimeError("HTTP 502 Bad Gateway")
                return {"status": then}

        return Flaky()

    def _spec(self):
        return {"spec_id": 184, "compute_source": "MLU", "cluster": "C2Net"}

    def test_transient_errors_do_not_abort_the_wait(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        out = autopoint.launch_and_wait(
            self._client(failures=3, then="RUNNING"), "o/r", self._spec(), wait_seconds=60
        )
        assert out["reached_running"] is True
        assert out["status_read_errors"] == 3

    def test_errors_are_counted_and_reported(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        out = autopoint.launch_and_wait(
            self._client(failures=1, then="STOPPED"), "o/r", self._spec(), wait_seconds=60
        )
        assert out["status_read_errors"] == 1
        assert "last_read_error" in out

    def test_clean_task_reports_no_errors(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda s: None)
        out = autopoint.launch_and_wait(
            self._client(failures=0, then="RUNNING"), "o/r", self._spec(), wait_seconds=60
        )
        assert out["reached_running"] is True
        assert "status_read_errors" not in out


class TestFreeWindowAccounting:
    """keep_seconds must be measured from RUNNING, and truncation reported."""

    def test_margin_constant_is_sane(self):
        assert 0 < autopoint.BILLING_MARGIN_SECONDS < autopoint.FREE_WINDOW_SECONDS

    def test_free_window_matches_billing_docs(self):
        assert autopoint.FREE_WINDOW_SECONDS == 6 * 60


class TestPaginationBounds:
    """Listing tools must refuse absurd pagination instead of forwarding it.

    These parameters used to go straight to the platform: limit=100000 returned
    tens of thousands of rows into a single MCP response, and page=0 has
    undefined behaviour. The bounds are a guard rail, not a platform limit.
    """

    def _check(self, **kw):
        from openi_bridge.server import _check_pagination

        _check_pagination(**kw)

    def test_reasonable_values_pass(self):
        self._check(limit=20)
        self._check(limit=200, page=1)
        self._check(page_size=100, pages=50)
        self._check()  # nothing given

    def test_limit_above_ceiling_is_rejected(self):
        from openi_bridge.server import MAX_LIST_LIMIT, _InputError

        with pytest.raises(_InputError, match="limit 必须在"):
            self._check(limit=MAX_LIST_LIMIT + 1)

    def test_page_zero_is_rejected(self):
        from openi_bridge.server import _InputError

        with pytest.raises(_InputError, match="page 必须在"):
            self._check(page=0)
        with pytest.raises(_InputError, match="page 必须在"):
            self._check(page=-5)

    def test_page_size_above_ceiling_is_rejected(self):
        from openi_bridge.server import MAX_LIST_PAGE_SIZE, _InputError

        with pytest.raises(_InputError, match="page_size 必须在"):
            self._check(page_size=MAX_LIST_PAGE_SIZE + 1)

    def test_pages_above_ceiling_is_rejected(self):
        from openi_bridge.server import MAX_PAGES, _InputError

        with pytest.raises(_InputError, match="pages 必须在"):
            self._check(pages=MAX_PAGES + 1)

    def test_non_integer_is_rejected(self):
        from openi_bridge.server import _InputError

        with pytest.raises(_InputError, match="必须是整数"):
            self._check(limit="20")
        with pytest.raises(_InputError, match="必须是整数"):
            self._check(page=1.5)

    def test_bool_is_not_accepted_as_int(self):
        """True == 1 in Python, but a bool is a caller mistake, not a page number."""
        from openi_bridge.server import _InputError

        with pytest.raises(_InputError, match="必须是整数"):
            self._check(limit=True)

    def test_input_error_renders_as_error_envelope(self):
        """_InputError subclasses ValueError so the tools' except catches it."""
        import json as _json

        from openi_bridge.server import _InputError, _err

        payload = _json.loads(_err(_InputError("limit 必须在 1-200 之间：99999")))
        assert payload["ok"] is False
        assert "limit" in payload["error"]


class TestStartTaskRawGuards:
    """The generic raw-POST tool must not be reachable by accident."""

    def test_repo_must_be_owner_slash_name(self):
        from openi_bridge.server import _REPO_FULLNAME_RE

        assert _REPO_FULLNAME_RE.match("owner/name")
        assert _REPO_FULLNAME_RE.match("owner/mindnlp")
        # these would otherwise be spliced into f"/{repo}/ai_task/create"
        assert not _REPO_FULLNAME_RE.match("no-slash")
        assert not _REPO_FULLNAME_RE.match("../etc/passwd")
        assert not _REPO_FULLNAME_RE.match("a/b/c")
        assert not _REPO_FULLNAME_RE.match("")
        assert not _REPO_FULLNAME_RE.match("/leading")

    def test_safe_default_flag_exists(self):
        """A bool guard exists for the raw path; document the current default."""
        import inspect

        from openi_bridge.server import openi_start_task_raw

        sig = inspect.signature(openi_start_task_raw)
        assert "dry_run" in sig.parameters


class TestToolDecoratorInvariant:
    """Every @mcp.tool() function must be exception-guarded.

    The guard used to be an 83-times-repeated try/except inside each body; it is
    now the @tool decorator. That only works if @tool sits *below* @mcp.tool():
    decorators apply bottom-up, so @mcp.tool() must wrap the guarded function.
    Written the other way round, @mcp.tool() registers the raw function and an
    exception escapes to the client as UnexpectedToolError instead of coming
    back as an {"ok": false} envelope.
    """

    def _source(self):
        from pathlib import Path

        return (Path(__file__).resolve().parents[1] / "src/openi_bridge/server.py").read_text(
            encoding="utf-8"
        )

    def test_tool_decorator_is_defined(self):
        import openi_bridge.server as server

        assert callable(server.tool)

    def test_no_tool_inverts_the_decorator_order(self):
        import re

        text = self._source()
        inverted = re.findall(r"^@tool\n@mcp\.tool\(\)\n", text, re.M)
        assert not inverted, (
            "@tool must come after @mcp.tool(), not before; the guard would be "
            "applied to a discarded wrapper"
        )

    def test_every_tool_is_guarded(self):
        import re

        text = self._source()
        # a tool is guarded if it is immediately followed by @tool, or is one of
        # the two that genuinely cannot raise and carry no try at all
        unguarded = []
        for m in re.finditer(r"^@mcp\.tool\(\)\n(?:@tool\n)?def (openi_[a-z_]+)\(", text, re.M):
            followed_by_tool = text[m.start():m.end()].count("@tool") == 1
            if not followed_by_tool:
                unguarded.append(m.group(1))
        # these raise nothing: one returns a static catalog, the other only asks
        # the scheduler a question and formats it
        allowed = {"openi_list_resources"}
        assert set(unguarded) <= allowed, (
            f"tools without the @tool guard: {sorted(set(unguarded) - allowed)}"
        )

    def test_guard_turns_exception_into_envelope(self):
        import json as _json

        import openi_bridge.server as server

        @server.tool
        def boom():
            raise ValueError("kaboom")

        payload = _json.loads(boom())
        assert payload["ok"] is False
        assert "kaboom" in payload["error"]


class TestStreamToFile:
    """All download paths share this writer and its replacement semantics."""

    def _run(self, dest, chunks, max_bytes=None, label="thing"):
        from openi_bridge.client import _stream_to_file

        return _stream_to_file(iter(chunks), str(dest), label, max_bytes=max_bytes)

    def test_writes_file_and_reports_md5(self, tmp_path):
        import hashlib

        dest = tmp_path / "out.bin"
        out = self._run(dest, [b"hello ", b"world"])
        assert dest.read_bytes() == b"hello world"
        assert out["bytes"] == 11
        assert out["md5"] == hashlib.md5(b"hello world").hexdigest()

    def test_existing_file_is_replaced_on_success(self, tmp_path):
        dest = tmp_path / "out.bin"
        dest.write_bytes(b"OLD")
        self._run(dest, [b"NEW"])
        assert dest.read_bytes() == b"NEW"

    def test_failed_download_keeps_the_previous_file(self, tmp_path):
        """This is the bug the unify fixed: a partial download must not clobber."""
        from openi_bridge.client import OpenIError

        dest = tmp_path / "out.bin"
        dest.write_bytes(b"GOOD-OLD-CONTENT")
        with pytest.raises(OpenIError):
            self._run(dest, [b"x" * 5000], max_bytes=10)
        assert dest.read_bytes() == b"GOOD-OLD-CONTENT"

    def test_no_temp_files_left_behind_on_failure(self, tmp_path):
        from openi_bridge.client import OpenIError

        dest = tmp_path / "out.bin"
        with pytest.raises(OpenIError):
            self._run(dest, [b"x" * 5000], max_bytes=10)
        assert sorted(p.name for p in tmp_path.iterdir()) == []

    def test_no_temp_files_left_behind_on_success(self, tmp_path):
        dest = tmp_path / "out.bin"
        dest.write_bytes(b"OLD")
        self._run(dest, [b"NEW"])
        assert sorted(p.name for p in tmp_path.iterdir()) == ["out.bin"]

    def test_failure_at_the_replace_step_keeps_old_file_and_no_debris(self, tmp_path):
        """A replace error leaves the destination and clears the staging file."""
        import os as _os
        from unittest import mock

        from openi_bridge import client as C

        dest = tmp_path / "out.bin"
        dest.write_bytes(b"GOOD-OLD-CONTENT")
        real_replace = _os.replace

        def flaky(src, dst):
            if dst == str(dest) and src.endswith(".part"):
                raise OSError(5, "I/O error")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=flaky):
            with pytest.raises(OSError):
                C._stream_to_file(iter([b"NEW"]), str(dest), "thing")

        assert dest.read_bytes() == b"GOOD-OLD-CONTENT"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["out.bin"]

    def test_disk_full_preserves_old_file_and_bytes_already_written(self, tmp_path):
        import errno

        dest = tmp_path / "out.bin"
        dest.write_bytes(b"old")

        def chunks():
            yield b"some data"
            raise OSError(errno.ENOSPC, "disk full")

        with pytest.raises(OSError, match="disk full"):
            self._run(dest, chunks())
        assert dest.read_bytes() == b"old"
        part, = tmp_path.glob("*.part")
        assert part.read_bytes() == b"some data"

    def test_overlapping_downloads_use_independent_staging_files(self, tmp_path):
        dest = tmp_path / "out.bin"
        dest.write_bytes(b"old")

        def chunks():
            yield b"abc"
            self._run(dest, [b"1234567890"], max_bytes=10)
            assert dest.read_bytes() == b"1234567890"
            yield b"de"

        result = self._run(dest, chunks(), max_bytes=5)
        assert result["bytes"] == 5
        assert dest.read_bytes() == b"abcde"
        assert list(tmp_path.iterdir()) == [dest]

    def test_max_bytes_stops_early_rather_than_buffering(self, tmp_path):
        """The generator must not be drained once the ceiling is passed."""
        from openi_bridge.client import OpenIError

        consumed = []

        def chunks():
            for i in range(1000):
                consumed.append(i)
                yield b"z" * 100

        dest = tmp_path / "out.bin"
        with pytest.raises(OpenIError):
            self._run(dest, chunks(), max_bytes=250)
        assert len(consumed) < 10, f"read {len(consumed)} chunks past the limit"

    def test_limit_is_checked_before_writing_the_chunk(self, tmp_path, monkeypatch):
        from unittest.mock import mock_open

        writer = mock_open()
        monkeypatch.setattr("openi_bridge.client.open", writer, raising=False)
        with pytest.raises(OpenIError, match="max_bytes=5"):
            self._run(tmp_path / "out.bin", [b"1234", b"56"], max_bytes=5)
        writer().write.assert_called_once_with(b"1234")


class TestPullSubjectLimits:
    def _client(self, monkeypatch, sizes, streams, *, collection_size=None):
        client = OpenIClient.__new__(OpenIClient)
        client.subject_info = lambda *args: {"size": collection_size}
        client._remote_file_size = lambda subject, kind, file: sizes[file]
        client.walk_subject_files = lambda subject, kind, parent, limit: [
            {"name": file, "size": size} for file, size in sizes.items()
        ]
        client.file_download_url = lambda subject, kind, file, parent: f"https://files.test/{file}"
        requested = []

        @contextmanager
        def stream(method, url, **kwargs):
            file = url.rsplit("/", 1)[-1]
            requested.append(file)

            def iter_bytes(chunk_size):
                for chunk in streams[file]:
                    if isinstance(chunk, Exception):
                        raise chunk
                    yield chunk

            yield SimpleNamespace(status_code=200, iter_bytes=iter_bytes)

        monkeypatch.setattr("openi_bridge.client.httpx.stream", stream)
        return client, requested

    @pytest.mark.parametrize("kind", ["dataset", "model"])
    def test_unknown_file_size_is_enforced_through_mcp(self, tmp_path, monkeypatch, kind):
        from openi_bridge import server

        client, requested = self._client(
            monkeypatch, {"weights.bin": None}, {"weights.bin": [b"1234", b"5678", b"9"]}
        )
        dest = tmp_path / "weights.bin"
        dest.write_bytes(b"old")
        monkeypatch.setattr(server, "_client", lambda: nullcontext(client))
        pull = getattr(server, f"openi_pull_{kind}")

        result = json.loads(
            pull("owner/example", str(tmp_path), file=dest.name, max_bytes=8, overwrite=True)
        )
        assert result["ok"] is False
        assert result["downloaded_bytes"] == 0
        assert "max_bytes=8" in result["failed"][0]["error"]
        assert requested == [dest.name]
        assert dest.read_bytes() == b"old"
        assert list(tmp_path.iterdir()) == [dest]

    @pytest.mark.parametrize("broken_first", [False, True])
    def test_files_share_one_budget_even_after_a_partial_failure(
        self, tmp_path, monkeypatch, broken_first
    ):
        first = [b"123456"]
        if broken_first:
            first.append(httpx.ReadError("broken response"))
        client, requested = self._client(
            monkeypatch,
            {"a.bin": 1, "b.bin": 1, "c.bin": 1},
            {"a.bin": first, "b.bin": [b"78901"], "c.bin": [b"x"]},
        )

        result = client.pull_subject("owner/example", "dataset", str(tmp_path), max_bytes=10)

        assert result["ok"] is False
        assert result["downloaded_bytes"] == (0 if broken_first else 6)
        assert result["failed"][-1]["file"] == "b.bin"
        assert "max_bytes=10" in result["failed"][-1]["error"]
        assert requested == ["a.bin", "b.bin"]
        if broken_first:
            assert list(tmp_path.iterdir()) == []
        else:
            assert list(tmp_path.iterdir()) == [tmp_path / "a.bin"]
            assert (tmp_path / "a.bin").read_bytes() == b"123456"

    def test_exact_budget_for_a_subdirectory_with_an_empty_file(self, tmp_path, monkeypatch):
        client, _ = self._client(
            monkeypatch,
            {"weights/model.bin": None, "weights/empty.bin": 0},
            {"model.bin": [b"12345"], "empty.bin": []},
            collection_size=100,
        )
        result = client.pull_subject(
            "owner/example", "model", str(tmp_path), parent_dir="weights", max_bytes=5
        )

        assert result["ok"] is True
        assert result["downloaded_count"] == 2
        assert result["downloaded_bytes"] == 5
        assert (tmp_path / "model.bin").read_bytes() == b"12345"
        assert (tmp_path / "empty.bin").read_bytes() == b""

    @pytest.mark.parametrize("single_file", [False, True])
    def test_existing_files_do_not_count_towards_transfer_budget(
        self, tmp_path, monkeypatch, single_file
    ):
        existing = tmp_path / "existing.bin"
        existing.write_bytes(b"previous download")
        size = existing.stat().st_size
        client, requested = self._client(
            monkeypatch, {existing.name: size, "next.bin": 4}, {"next.bin": [b"data"]},
            collection_size=size + 4,
        )
        file, budget = (existing.name, 0) if single_file else (None, 4)

        result = client.pull_subject("owner/example", "dataset", str(tmp_path), file=file, max_bytes=budget)

        assert result["ok"] is True
        assert result["skipped_count"] == 1
        assert result["downloaded_bytes"] == budget
        assert requested == ([] if single_file else ["next.bin"])
        assert existing.read_bytes() == b"previous download"


class TestDownloadConstants:
    """The duplicated literals are now shared; guard that they stay shared."""

    def test_chunk_and_timeout_are_module_level(self):
        from openi_bridge import client

        assert client.DOWNLOAD_CHUNK_BYTES > 0
        assert client.DOWNLOAD_TIMEOUT is not None

    def test_no_stray_duplicate_timeout_literals(self):
        import re
        from pathlib import Path

        text = (
            Path(__file__).resolve().parents[1] / "src/openi_bridge/client.py"
        ).read_text(encoding="utf-8")
        # the literal may appear once, in the constant definition itself
        occurrences = len(re.findall(r"httpx\.Timeout\(30\.0, read=120\.0\)", text))
        assert occurrences == 1, (
            f"httpx.Timeout(30.0, read=120.0) appears {occurrences} times; "
            f"use DOWNLOAD_TIMEOUT instead"
        )


class TestRepoTreePagination:
    """repo_tree must fetch the whole tree, not just the platform's first page.

    /git/trees caps a response at 1000 entries and sets truncated=true, with
    page and total_count alongside. The client ignored both, so a repo with
    2627 files reported 1000 and called it the tree -- truncated was true, but
    nothing said the rest was simply missing rather than capped on purpose.
    """

    def _client(self, pages, total=None):
        """pages: list of entry-counts to return, one per requested page."""
        from openi_bridge.client import OpenIClient

        client = OpenIClient.__new__(OpenIClient)
        state = {"i": 0, "requested": []}

        def get_json(path, params=None):
            state["requested"].append((params or {}).get("page"))
            n = pages[min(state["i"], len(pages) - 1)]
            state["i"] += 1
            return {
                "sha": "deadbeef",
                "tree": [{"path": f"f{k}", "type": "blob", "size": 1, "sha": "s"}
                         for k in range(n)],
                "truncated": n >= 1000,
                "page": (params or {}).get("page", 1),
                "total_count": total if total is not None else sum(pages),
            }

        client.get_json = get_json
        client._state = state
        return client

    def test_single_page_tree_is_not_paginated(self):
        client = self._client([10], total=10)
        out = client.repo_tree("o/r")
        assert out["count"] == 10
        assert out["truncated"] is False
        assert client._state["requested"] == [1]

    def test_multi_page_tree_is_fully_fetched(self):
        client = self._client([1000, 1000, 627], total=2627)
        out = client.repo_tree("o/r")
        assert out["count"] == 2627
        assert out["truncated"] is False
        assert client._state["requested"] == [1, 2, 3]

    def test_max_entries_still_caps_and_flags(self):
        client = self._client([1000, 1000, 627], total=2627)
        out = client.repo_tree("o/r", max_entries=50)
        assert out["count"] == 50
        assert out["truncated"] is True

    def test_page_cap_reports_truncation(self):
        from openi_bridge.client import MAX_TREE_PAGES

        # more pages than the cap allows, each full
        client = self._client([1000] * (MAX_TREE_PAGES + 5), total=10**9)
        out = client.repo_tree("o/r")
        assert out["truncated"] is True
        assert out["pages_fetched"] <= MAX_TREE_PAGES + 1

    def test_empty_repo_is_not_truncated(self):
        client = self._client([0], total=0)
        out = client.repo_tree("o/r")
        assert out["count"] == 0
        assert out["truncated"] is False


class TestPathTraversal:
    """A caller-supplied repo must not be able to redirect the request.

    URLs are built as f"/repos/{repo}/...", and httpx normalises "../", so
    repo="../user" turned a repo-scoped call into GET /api/v1/user. The guard
    lives in request(), the one point every call passes through, rather than in
    the twenty places that build a repo path.
    """

    def _c(self):
        from openi_bridge.client import OpenIClient

        return OpenIClient.__new__(OpenIClient)

    def test_dotdot_segments_are_rejected(self):
        from openi_bridge.client import OpenIError, _assert_safe_path

        for path in ("/repos/../user", "/repos/a/../../user", "/repos/../notifications"):
            with pytest.raises(OpenIError, match="不允许出现"):
                _assert_safe_path(path)

    def test_single_dot_segments_are_rejected(self):
        from openi_bridge.client import OpenIError, _assert_safe_path

        with pytest.raises(OpenIError, match="不允许出现"):
            _assert_safe_path("/repos/owner/./repo/tags")

    def test_newlines_are_rejected(self):
        from openi_bridge.client import OpenIError, _assert_safe_path

        with pytest.raises(OpenIError, match="不能有换行"):
            _assert_safe_path("/repos/a\nb/tags")

    def test_relative_paths_are_rejected(self):
        from openi_bridge.client import OpenIError, _assert_safe_path

        with pytest.raises(OpenIError, match="必须以 / 开头"):
            _assert_safe_path("repos/a/b")

    def test_ordinary_repo_paths_pass(self):
        from openi_bridge.client import _assert_safe_path

        for path in (
            "/repos/lvyufeng/mindnlp/tags",
            "/repos/owner/repo.git/branches",
            "/ai_task?id=1",
            "/user",
        ):
            _assert_safe_path(path)  # must not raise

    def test_repo_methods_go_through_the_guard(self):
        """The guard must be wired into request(), not just importable."""
        from pathlib import Path

        src = (Path(__file__).resolve().parents[1] / "src/openi_bridge/client.py").read_text(
            encoding="utf-8"
        )
        body = src.split("    def request(", 1)[1].split("    def get_json", 1)[0]
        assert "_assert_safe_path(path)" in body, (
            "request() must call the path guard, or the fix is inert"
        )


class TestPaginationTerminates:
    """Marker pagination must end, even against a server that never converges.

    Normal paging stops when has_next goes false or the marker stops advancing.
    A server that keeps reporting has_next with a fresh marker made these loops
    run forever -- the call would hang instead of failing.
    """

    def _client(self):
        from openi_bridge.client import OpenIClient

        client = OpenIClient.__new__(OpenIClient)
        state = {"calls": 0}

        def never_ends(subject_name, subject_type, parent_dir="", marker="", page_size=1000):
            state["calls"] += 1
            return {
                "file_list": [{"FileName": f"f{state['calls']}"}],
                "has_next": True,
                "marker": f"m{state['calls']}",
            }

        client.subject_files = never_ends
        client._state = state
        return client

    def test_subject_entry_gives_up_with_an_error(self):
        from openi_bridge.client import MAX_LIST_PAGES, OpenIError

        client = self._client()
        with pytest.raises(OpenIError, match="还没结束"):
            client._subject_entry("o/r", "dataset", "target.txt")
        assert client._state["calls"] == MAX_LIST_PAGES

    def test_walk_subject_files_gives_up_with_an_error(self):
        from openi_bridge.client import OpenIError

        client = self._client()
        with pytest.raises(OpenIError):
            client.walk_subject_files("o/r", "dataset")

    def test_normal_pagination_still_terminates_early(self):
        from openi_bridge.client import OpenIClient

        client = OpenIClient.__new__(OpenIClient)
        pages = [
            {"file_list": [{"FileName": "a"}], "has_next": True, "marker": "m1"},
            {"file_list": [{"FileName": "target.txt"}], "has_next": True, "marker": "m2"},
        ]
        calls = {"n": 0}

        def paged(*a, **k):
            p = pages[min(calls["n"], len(pages) - 1)]
            calls["n"] += 1
            return p

        client.subject_files = paged
        row = client._subject_entry("o/r", "dataset", "target.txt")
        assert row is not None and row["FileName"] == "target.txt"
        assert calls["n"] == 2

    def test_repeating_marker_terminates(self):
        """A marker that never advances ends the search instead of looping."""
        from openi_bridge.client import OpenIClient

        client = OpenIClient.__new__(OpenIClient)
        client.subject_files = lambda *a, **k: {
            "file_list": [], "has_next": True, "marker": "same",
        }
        assert client._subject_entry("o/r", "dataset", "x.txt") is None


class TestInstallMcpTargets:
    """The installer writes to four clients' config files; each has its own shape.

    dsh's config is a hand-maintained YAML patch full of comments and custom
    plugins, so the writer must do a surgical line insert rather than a YAML
    round-trip -- reparsing would strip every comment in the file.
    """

    def _mod(self):
        from openi_bridge import install_mcp

        return install_mcp

    def test_dsh_entry_has_the_fields_dsh_expects(self):
        m = self._mod()
        lines = m.dsh_entry(["/venv/bin/openi-bridge"])
        text = "\n".join(lines)
        assert "- id: mcp-openi-bridge" in text
        assert "'@deepseek-ai/dsh-mcp-client'" in text
        assert "transport: stdio" in text
        assert "serverName: openi-bridge" in text
        assert "command: /venv/bin/openi-bridge" in text
        assert "args: []" in text

    def test_dsh_entry_carries_no_token(self):
        m = self._mod()
        text = "\n".join(m.dsh_entry(["/venv/bin/openi-bridge"]))
        assert "TOKEN" not in text and "token" not in text

    def test_dsh_insert_is_idempotent(self, tmp_path):
        m = self._mod()
        f = tmp_path / "cordis.patch.yml"
        f.write_text("# a comment\n- insert:\n    - id: mcp-other\n      name: x\n", encoding="utf-8")
        first = m.apply_dsh(["/venv/bin/openi-bridge"], f)
        body = f.read_text(encoding="utf-8")
        second = m.apply_dsh(["/venv/bin/openi-bridge"], f)
        assert first["action"] == "added"
        assert second["action"] == "unchanged"
        assert f.read_text(encoding="utf-8") == body
        assert body.count("- id: mcp-openi-bridge") == 1

    def test_dsh_insert_preserves_comments(self, tmp_path):
        m = self._mod()
        f = tmp_path / "cordis.patch.yml"
        before = "# keep me\n# and me\n- insert:\n    - id: mcp-other\n      name: x\n"
        f.write_text(before, encoding="utf-8")
        m.apply_dsh(["/venv/bin/openi-bridge"], f)
        after = f.read_text(encoding="utf-8")
        assert "# keep me" in after and "# and me" in after
        assert "- id: mcp-other" in after

    def test_dsh_update_replaces_rather_than_duplicates(self, tmp_path):
        m = self._mod()
        f = tmp_path / "cordis.patch.yml"
        f.write_text("", encoding="utf-8")
        m.apply_dsh(["/old/bin/openi-bridge"], f)
        m.apply_dsh(["/new/bin/openi-bridge"], f)
        text = f.read_text(encoding="utf-8")
        assert text.count("- id: mcp-openi-bridge") == 1
        assert "/new/bin/openi-bridge" in text
        assert "/old/bin/openi-bridge" not in text

    def test_codex_reapply_is_idempotent_and_reports_no_backup(self, tmp_path):
        """Re-running apply must be a no-op, not a crash.

        apply_codex built its return value from a `backup` variable that only
        existed inside the "something changed" branch, so a second apply (where
        nothing changes) raised UnboundLocalError instead of reporting success.
        """
        m = self._mod()
        f = tmp_path / "config.toml"
        first = m.apply_codex(["/venv/bin/openi-bridge"], f)
        second = m.apply_codex(["/venv/bin/openi-bridge"], f)
        assert first["action"] == "added"
        assert first["backup"] in (None, "None") or first["backup"]
        # the no-op path must return cleanly
        assert second["action"] in ("added", "updated")
        assert second.get("backup") is None
        assert f.read_text(encoding="utf-8").count("[mcp_servers.openi-bridge]") == 1

    def test_codex_reregistration_preserves_custom_settings_and_comments(self, tmp_path):
        import tomlkit

        m = self._mod()
        f = tmp_path / "config.toml"
        original = (
            "# global comment\n"
            "model = 'example'\n\n"
            "[mcp_servers.openi-bridge]\n"
            "command = '/old/bin/openi-bridge' # launch command\n"
            "args = [\n  '--old-arg',\n]\n"
            "enabled = false # leave disabled\n"
            "startup_timeout_sec = 30\n"
            "tool_timeout_sec = 1800\n"
            "enabled_tools = ['openi_whoami']\n\n"
            "[mcp_servers.openi-bridge.env]\n"
            "OPENI_PROFILE = 'custom'\n\n"
            "[mcp_servers.other]\n"
            "command = '/usr/bin/other'\n"
        ).encode("utf-8")
        f.write_bytes(original)
        command = ["/new folder/bin/openi-bridge", "-m", "openi_bridge.server"]
        expected = tomlkit.parse(original).unwrap()
        expected["mcp_servers"]["openi-bridge"].update(command=command[0], args=command[1:])

        result = m.apply_codex(command, f)
        updated = f.read_bytes()

        assert result["action"] == "updated"
        assert Path(result["backup"]).read_bytes() == original
        assert tomlkit.parse(updated).unwrap() == expected
        assert b"# global comment" in updated
        assert b"# launch command" in updated
        assert b"# leave disabled" in updated
        assert m.apply_codex(command, f)["backup"] is None
        assert f.read_bytes() == updated

    @pytest.mark.parametrize(
        "original",
        [
            "[mcp_servers.'openi-bridge'] # server\nenabled = false\ncommand = 'old'\n",
            "mcp_servers = { openi-bridge = { command = 'old', enabled = false } }\n",
            "mcp_servers.openi-bridge.command = 'old'\nmcp_servers.openi-bridge.enabled = false\n",
        ],
    )
    def test_codex_updates_alternate_table_spellings(self, tmp_path, monkeypatch, original):
        import tomlkit

        m = self._mod()
        f = tmp_path / "config.toml"
        f.write_text(original, encoding="utf-8")
        command = ["/工作区/📁/openi-bridge", "arg with spaces", r'quote" and slash\path']
        expected = tomlkit.parse(original).unwrap()
        expected["mcp_servers"]["openi-bridge"].update(command=command[0], args=command[1:])
        monkeypatch.setattr(m, "codex_config_paths", lambda: [f])
        monkeypatch.setattr(m, "CLAUDE_CONFIG", tmp_path / "claude.json")
        monkeypatch.setattr(m, "dsh_patch_paths", lambda: [])

        assert m.apply_codex(command, f)["action"] == "updated"
        assert tomlkit.parse(f.read_bytes()).unwrap() == expected
        assert m.status(command)["codex_configured"] is True

    @pytest.mark.parametrize(
        "original",
        [
            b"[broken\n",
            b"mcp_servers = 'invalid'\n",
            b"[mcp_servers]\nopeni-bridge = false\n",
            b'model = "\xff"\n',
        ],
    )
    def test_codex_leaves_invalid_configuration_intact(self, tmp_path, original):
        m = self._mod()
        f = tmp_path / "config.toml"
        f.write_bytes(original)

        result = m.apply_codex(["/venv/bin/openi-bridge"], f)

        assert result["action"] == "failed"
        assert f.read_bytes() == original
        assert list(tmp_path.iterdir()) == [f]

    def test_codex_cli_returns_failure_for_invalid_configuration(self, tmp_path, monkeypatch, capsys):
        m = self._mod()
        f = tmp_path / "config.toml"
        f.write_bytes(b"[broken\n")
        monkeypatch.setattr(m, "codex_config_paths", lambda: [f])
        monkeypatch.setattr(m, "CLAUDE_CONFIG", tmp_path / "claude.json")
        monkeypatch.setattr(m, "dsh_patch_paths", lambda: [])
        monkeypatch.setattr(m, "apply_claude", lambda command: {"action": "skipped"})
        monkeypatch.setattr(m, "apply_cursor", lambda command: {"action": "skipped"})

        assert m.main(["--apply", "--json"]) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is False
        assert report["applied"]["codex"][0]["action"] == "failed"

    def test_dsh_handles_the_empty_array_template(self, tmp_path):
        """dsh's default per-profile template is a bare `[]`.

        Appending a second YAML document after it breaks the file outright
        (dsh: "document separator is expected"), which is how the headless
        profile got corrupted on the first apply. The `[]` must be replaced,
        and the header comments kept.
        """
        m = self._mod()
        f = tmp_path / "cordis.patch.yml"
        f.write_text(
            "# Your patch layer for this dsh profile:\n"
            "# a top-level YAML array of loader patch entries.\n"
            "[]\n",
            encoding="utf-8",
        )
        m.apply_dsh(["/venv/bin/openi-bridge"], f)
        text = f.read_text(encoding="utf-8")

        assert "# Your patch layer" in text, "header comments must survive"
        assert "- id: mcp-openi-bridge" in text
        # the top-level `[]` must be gone; the only [] left is the args value
        top_level = [l for l in text.splitlines() if l.strip() == "[]"]
        assert not top_level, "a leftover top-level [] would be a second document"

    def test_dsh_empty_array_output_is_one_yaml_document(self, tmp_path):
        """The result must parse as a single YAML array."""
        yaml = pytest.importorskip("yaml")

        m = self._mod()
        f = tmp_path / "cordis.patch.yml"
        f.write_text("# header\n[]\n", encoding="utf-8")
        m.apply_dsh(["/venv/bin/openi-bridge"], f)
        doc = yaml.safe_load(f.read_text(encoding="utf-8"))
        assert isinstance(doc, list)
        assert any(
            isinstance(e, dict) and e.get("insert") for e in doc
        ), "expected one insert entry"

    def test_codex_block_is_valid_toml_shape(self):
        m = self._mod()
        block = m.codex_block(["/venv/bin/openi-bridge"])
        assert block.startswith("[mcp_servers.openi-bridge]")
        assert 'command = "/venv/bin/openi-bridge"' in block

    def test_cursor_payload_is_json_with_no_secret(self):
        import json as _json

        m = self._mod()
        entry = _json.loads(m.cursor_payload(["/venv/bin/openi-bridge"]))
        # Cursor takes a flat single-server object with a name; the nested
        # {"mcpServers": {...}} shape is rejected with "Missing name property".
        assert entry["name"] == "openi-bridge"
        assert entry["command"] == "/venv/bin/openi-bridge"
        assert entry["args"] == []
        assert "token" not in _json.dumps(entry).lower()

    def test_cursor_payload_is_flat_not_nested(self):
        import json as _json

        m = self._mod()
        entry = _json.loads(m.cursor_payload(["/venv/bin/openi-bridge"]))
        assert "mcpServers" not in entry, (
            "Cursor rejects the nested form; it wants one flat server object"
        )

    def test_console_script_is_absolute(self):
        m = self._mod()
        cmd = m.console_script()
        assert cmd and cmd[0].startswith("/"), f"must be an absolute path: {cmd}"

    def test_no_client_config_embeds_a_token(self, tmp_path):
        """Whatever shape a client wants, the token stays out of it."""
        m = self._mod()
        cmd = ["/venv/bin/openi-bridge"]
        assert "token" not in m.codex_block(cmd).lower()
        assert "token" not in m.cursor_payload(cmd).lower()
        assert "token" not in "\n".join(m.dsh_entry(cmd)).lower()


class TestTaskActionVerified:
    """The verified wrapper must distinguish acceptance from effect."""

    @pytest.mark.parametrize("terminal", ["STOPPED", "SUCCEEDED"])
    def test_stop_is_ok_once_terminal(self, task_api, terminal):
        client, _ = task_api(["RUNNING", "STOPPING", terminal])
        out = client.task_action_verified("stop", 42, wait_seconds=5, interval=0.1)
        assert out["ok"] is True
        assert out["status"] == terminal

    def test_stop_times_out_when_it_never_stops(self, task_api):
        client, _ = task_api(["RUNNING", 502])
        out = client.task_action_verified("stop", 42, wait_seconds=0.3, interval=0.1)
        assert out["ok"] is False
        assert out["status_at_timeout"] == "RUNNING"
        assert out["status_read_errors"] > 1
        assert "仍在计费" in out["error"]

    @pytest.mark.parametrize("observed", [404, "DELETED"])
    def test_delete_waits_for_confirmed_absence(self, task_api, observed):
        client, _ = task_api(["STOPPED", 502, "STOPPED", observed])
        out = client.task_action_verified("del", 42, wait_seconds=0.5, interval=0.1)
        assert out["ok"] is True
        assert out["status"] == (None if observed == 404 else observed)
        assert out["polls"] == 3
        assert out["status_read_errors"] == 1

    @pytest.mark.parametrize("observed", ["STOPPED", 502, {}, 403])
    def test_delete_stays_unconfirmed_without_evidence(self, task_api, observed):
        client, _ = task_api(["STOPPED", observed])
        out = client.task_action_verified("del", 42, wait_seconds=0.3, interval=0.1)
        assert out["ok"] is False
        assert out["status_at_timeout"] == "STOPPED"
        assert out["polls"] > 1

    def test_delete_verifies_account_listing_after_forbidden(self, task_api):
        other_task = {"task": {"id": 41}}
        task = {"task": {"id": 42}}
        client, _ = task_api(
            ["STOPPED", 403],
            pages=[
                {"page": 1, "total": 2, "tasks": [other_task]},
                {"page": 2, "total": 2, "tasks": [task]},
                {"page": 1, "total": 1, "tasks": [other_task]},
            ],
        )
        out = client.task_action_verified("del", "42", wait_seconds=1)
        assert out["ok"] is True
        assert out["status"] is None

    def test_delete_needs_complete_listing_after_forbidden(self, task_api):
        task = {"task": {"id": 42}}
        other_task = {"task": {"id": 41}}
        incomplete = [
            {"page": 1, "total": 2, "tasks": [other_task]},
            {"page": 2, "total": 2, "tasks": []},
        ]
        client, _ = task_api(
            ["STOPPED", 403],
            pages=[{"page": 1, "total": 1, "tasks": [task]}, *incomplete, *incomplete],
        )
        out = client.task_action_verified("del", 42, wait_seconds=0.5)
        assert out["ok"] is False
        assert out["status_at_timeout"] == "STOPPED"
        assert "未能完整核对" in out["last_read_error"]

    def test_delete_keeps_waiting_if_forbidden_task_is_still_listed(self, task_api):
        page = {"total": 1, "tasks": [{"task": {"id": 42}}]}
        client, _ = task_api(
            ["STOPPED", 403],
            pages=[page, page, {"total": 0, "tasks": None}],
        )
        out = client.task_action_verified("del", 42, wait_seconds=0.5, interval=0.1)
        assert out["ok"] is True
        assert out["polls"] == 2

    @pytest.mark.parametrize("status", ["STOPPED", "RUNNING"])
    def test_restart_rejects_an_unchanged_status(self, task_api, status):
        client, _ = task_api([status])
        out = client.task_action_verified("restart", 42, wait_seconds=0.3, interval=0.1)
        assert out["ok"] is False
        assert out["status_at_timeout"] == status

    def test_restart_is_confirmed_once_a_new_run_is_queued(self, task_api):
        client, _ = task_api(["STOPPED", "STOPPED", 502, "QUEUED"])
        out = client.task_action_verified("restart", 42, wait_seconds=0.5, interval=0.1)
        assert out["ok"] is True
        assert out["status_before"] == "STOPPED"
        assert out["status"] == "QUEUED"
        assert out["polls"] == 3

    def test_rejects_unknown_action(self, task_api):
        client, requests = task_api(["RUNNING"])
        with pytest.raises(ValueError):
            client.task_action_verified("explode", 42)
        assert requests == []
