import hashlib
import json
from contextlib import nullcontext

import httpx
import pytest

from openi_bridge import client as client_module
from openi_bridge.auth import Credentials
from openi_bridge.client import OpenIClient


@pytest.mark.parametrize("subject_type", ["dataset", "model"])
@pytest.mark.parametrize(("direct_reply", "multipart_reply", "expected", "error"), [
    ({"code": 0}, {"Code": "0", "Data": {}}, (True, True), None),
    ({"code": 99, "msg": "registration rejected"}, {"code": 0}, (False, True), "registration rejected"),
    ({"code": 0}, {"Code": 99, "Msg": "registration rejected"}, (True, False), "registration rejected"),
    (httpx.Response(502), {"code": 0}, (False, True), "HTTP 502"),
    ({}, {"data": {}}, (False, False), "缺少业务码"),
])
def test_upload_counts_only_registered_files(
    monkeypatch, tmp_path, subject_type, direct_reply, multipart_reply, expected, error,
):
    from openi_bridge import server

    endpoint = "dataset" if subject_type == "dataset" else "aimodel"
    responses = {
        ("GET", endpoint): {"id": "subject-id", "can_edit_file": True},
        ("GET", "storage/summary"): {"storage_limit": -1},
        ("GET", "upload/direct/get_upload_url"): {"url": "https://objects.test/direct"},
        ("GET", "upload/get_chunks"): {},
        ("GET", "upload/new_multipart"): {"uuid": "upload-id"},
        ("GET", "upload/get_multipart_url"): {"url": "https://objects.test/multipart"},
        ("POST", "upload/direct/complete_upload"): direct_reply,
        ("POST", "upload/complete_multipart"): multipart_reply,
    }
    registered = []

    def handle(request):
        path = request.url.path.removeprefix("/api/v1/")
        if path == "upload/direct/complete_upload":
            registered.extend(json.loads(request.content)["file_name_list"])
        response = responses[request.method, path]
        if isinstance(response, httpx.Response):
            return httpx.Response(response.status_code, content=response.content)
        return httpx.Response(200, json=response)

    local_files = {"a.txt": b"a", "b.txt": b"b", "weights.bin": b"weights"}
    for name, contents in local_files.items():
        (tmp_path / name).write_bytes(contents)
    client = OpenIClient.__new__(OpenIClient)
    client.creds = Credentials("https://openi.test", "fixture-token")
    sent = []
    monkeypatch.setattr(client, "_put_to_url", lambda url, payload, *args: sent.append(payload))
    monkeypatch.setattr(client_module, "DIRECT_UPLOAD_MAX", 1)
    monkeypatch.setattr(server, "_client", lambda: nullcontext(client))
    upload = server.openi_upload_dataset_files if subject_type == "dataset" else server.openi_upload_model_files

    with httpx.Client(
        base_url="https://openi.test/api/v1", transport=httpx.MockTransport(handle),
    ) as client._http:
        report = json.loads(upload("owner/example", [str(tmp_path / name) for name in local_files]))

    assert sent == list(local_files.values())
    assert registered == ["a.txt", "b.txt"]
    direct_ok, multipart_ok = expected
    files = {record["name"]: record for record in report["files"]}
    assert [record["ok"] for record in files.values()] == [direct_ok, direct_ok, multipart_ok]
    for record in files.values():
        if record["ok"]:
            assert "error" not in record
        else:
            assert error in record["error"]
    assert report["ok"] is all(expected)
    assert report["uploaded_count"] == 2 * direct_ok + multipart_ok
    assert report["failed_count"] == len(local_files) - report["uploaded_count"]
    assert report["uploaded_bytes"] == sum(len(local_files[name]) for name, record in files.items() if record["ok"])


@pytest.fixture
def multipart_api(monkeypatch):
    from openi_bridge import server

    monkeypatch.setattr(client_module, "CHUNK_SIZE", 4)
    monkeypatch.setattr(client_module, "DIRECT_UPLOAD_MAX", 4)

    def run(file, lookup, *, remote_dir="", verify_url=None):
        requests, sent = [], []

        def handle(request):
            path = request.url.path.removeprefix("/api/v1/")
            requests.append((path, dict(request.url.params)))
            if path == "upload/get_chunks":
                result = lookup(request.url.params["md5"])
            elif path == "upload/get_multipart_url":
                session = request.url.params["uuid"]
                part = request.url.params["chunk_number"]
                result = {"url": f"https://objects.test/{session}/{part}"}
            else:
                responses = {
                    "aimodel": {"id": "subject-id", "can_edit_file": True},
                    "storage/summary": {"storage_limit": -1},
                    "upload/new_multipart": {"uuid": "new-upload"},
                    "upload/complete_multipart": {"code": 0},
                }
                result = responses[path]
            return httpx.Response(200, json=result)

        client = OpenIClient.__new__(OpenIClient)
        client.creds = Credentials("https://openi.test", "fixture-token")
        monkeypatch.setattr(client, "_put_to_url", lambda url, payload: sent.append((url, payload)))
        monkeypatch.setattr(server, "_client", lambda: nullcontext(client))
        if verify_url is not None:
            monkeypatch.setattr(client, "file_download_url", verify_url)
        with httpx.Client(
            base_url="https://openi.test/api/v1", transport=httpx.MockTransport(handle),
        ) as client._http:
            report = json.loads(server.openi_upload_model_files(
                "owner/example", [str(file)], remote_dir=remote_dir,
            ))
        return report, requests, sent

    return run


@pytest.mark.parametrize(("remote", "status", "error"), [
    (b"abcdEFGHij", 200, None),
    (b"abcdEFGHix", 200, "内容与本地不一致"),
    (b"abcdEFGH", 200, "内容与本地不一致"),
    (b"", 403, "HTTP 403"),
])
def test_same_name_completed_upload_requires_content_match(multipart_api, monkeypatch, tmp_path, remote, status, error):
    weights = tmp_path / "weights.bin"
    contents = b"abcdEFGHij"
    weights.write_bytes(contents)
    downloads = []

    def download_url(subject, kind, file, parent):
        assert (subject, kind, file, parent) == ("owner/example", "model", "weights.bin", "ckpt")
        return "https://objects.test/weights"

    def download(request):
        downloads.append(request.url.path)
        return httpx.Response(status, content=remote)

    with httpx.Client(transport=httpx.MockTransport(download)) as storage:
        monkeypatch.setattr(client_module.httpx, "stream", storage.stream)
        report, requests, sent = multipart_api(
            weights, lambda md5: {"uploaded": 1, "uuid": "older-upload"},
            remote_dir="ckpt", verify_url=download_url,
        )

    assert downloads == ["/weights"]
    assert dict(requests)["upload/get_chunks"]["md5"] == hashlib.md5(contents).hexdigest()
    assert "upload/complete_multipart" not in dict(requests) and not sent
    result, = report["files"]
    if error is None:
        assert report["ok"] is True and result["already_present"] is True
    else:
        assert report["ok"] is False and report["uploaded_count"] == 0
        assert error in result["error"]


@pytest.mark.parametrize("previous", ["same", "changed", "legacy_sample"])
def test_resume_uses_the_entire_file_digest(multipart_api, tmp_path, previous):
    path = tmp_path / "weights.bin"
    contents = b"abcdEFGHij"
    path.write_bytes(contents)
    previous_contents = {
        "same": contents,
        "changed": b"abcxEFGHij",
        "legacy_sample": b"abEFij",
    }[previous]
    previous_digest = hashlib.md5(previous_contents).hexdigest()

    def lookup(md5):
        return {"uuid": "previous", "uploaded": 0, "chunks": [1]} if md5 == previous_digest else {}

    report, requests, sent = multipart_api(path, lookup)

    assert report["ok"] is True
    assert dict(requests)["upload/get_chunks"]["md5"] == hashlib.md5(contents).hexdigest()
    if previous == "same":
        assert sent == [("https://objects.test/previous/2", b"EFGH"), ("https://objects.test/previous/3", b"ij")]
    else:
        assert dict(requests)["upload/new_multipart"]["md5"] == hashlib.md5(contents).hexdigest()
        assert [payload for _, payload in sent] == [b"abcd", b"EFGH", b"ij"]
        assert all("/new-upload/" in url for url, _ in sent)


def test_does_not_finalize_when_source_changes_after_hashing(multipart_api, tmp_path):
    weights = tmp_path / "weights.bin"
    weights.write_bytes(b"abcdEFGHij")

    def lookup(md5):
        weights.write_bytes(b"abcdEFGHijkl")
        return {}

    report, requests, _ = multipart_api(weights, lookup)

    assert report["ok"] is False
    assert "发生变化" in report["files"][0]["error"]
    assert "upload/complete_multipart" not in dict(requests)
