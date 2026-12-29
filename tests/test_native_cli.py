"""Exercise the terminal interface without the upstream CLI or any live service."""

import builtins
import json
import subprocess
import sys
from unittest.mock import Mock

import httpx
import pytest
from openi import accounts, image, task
from openi.task import remote

from openi_bridge import cli


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    original = builtins.__import__

    def sdk_only(name, *args, **kwargs):
        if name == "openi.__main__" or name.startswith("openi.commands"):
            pytest.fail(f"bridge imported upstream CLI module {name}")
        return original(name, *args, **kwargs)

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network or subprocess")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENI_TOKEN", "synthetic")
    monkeypatch.setattr(builtins, "__import__", sdk_only)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(httpx.Client, "send", unexpected)
    monkeypatch.setattr(httpx.AsyncClient, "send", unexpected)


def invoke(monkeypatch, *words):
    monkeypatch.setattr(sys, "argv", ["openi-bridge", *words])
    return cli.main()


def test_command_help_without_official_cli(monkeypatch, capsys):
    groups = {
        "": "login logout whoami notice",
        "org": "list",
        "repo": "list info create",
        "dataset": "list info create upload download",
        "model": "list info create upload download",
        "image": "list status save",
        "task": "types specs balance list create-retrieve stop restart delete",
        "task create": "train debug onlineinference",
        "task info": "detail runtime endpoint-url debug-url logs",
        "task info output": "list download",
        "task remote": "shell",
        "task remote files": "upload download",
        "task remote kernel": "list create info run interrupt restart delete",
    }
    for group, leaves in groups.items():
        for leaf in leaves.split():
            with pytest.raises(SystemExit) as result:
                invoke(monkeypatch, *group.split(), leaf, "--help")
            assert result.value.code == 0
            assert "openi-bridge" in capsys.readouterr().out


def test_task_create_and_alias_use_bridge_credentials(monkeypatch, capsys):
    create = Mock(return_value={"code": 0, "data": {"id": 101}})
    monkeypatch.setattr(task, "create", create)
    assert invoke(monkeypatch, "t", "create", "train", "--spec-id", "41", "--compute-source", "GPU",
                  "--image-id", "toy", "--repo-full-name", "team/proj", "--repo-boot-file", "run.py",
                  "--datasets", "a/one,b/two", "--repo-boot-file-args", "steps=2,lr=0.01",
                  "--idempotency-key", "example-1", "--json") == 0
    assert json.loads(capsys.readouterr().out)["data"]["id"] == 101
    values = create.call_args.kwargs
    assert values["job_type"] == "TRAIN" and values["spec_id"] == 41
    assert values["repo_boot_file_args"] == ["steps=2", "lr=0.01"]
    assert values["datasets"] == ["a/one", "b/two"] and values["token"] == "synthetic"


def test_shell_error_and_missing_confirmation(monkeypatch, capsys):
    shell = Mock(return_value={"code": 3, "msg": "error"})
    monkeypatch.setattr(remote, "shell", shell)
    assert invoke(monkeypatch, "t", "remote", "sh", "7", "--command", "pwd", "--json") == 1
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert shell.call_args.kwargs["command"] == "pwd" and shell.call_args.kwargs["task_id"] == 7
    save = Mock()
    monkeypatch.setattr(image, "save", save)
    with pytest.raises(SystemExit) as error:
        invoke(monkeypatch, "image", "save", "7", "--image-name", "demo", "--description", "test",
               "--framework", "pt", "--python-version", "3.12")
    assert error.value.code == 2
    save.assert_not_called()


def test_account_actions_do_not_run_upstream_cli(monkeypatch, capsys):
    login = Mock(return_value={"code": 0, "data": {"username": "alice"}})
    monkeypatch.setattr(accounts, "login", login)
    monkeypatch.setattr("getpass.getpass", lambda _: "example-value")
    assert invoke(monkeypatch, "login") == 0
    login.assert_called_once_with(token="example-value")
    assert "example-value" not in capsys.readouterr().out
    switch = Mock(return_value={"username": "alice", "endpoint": "https://test.invalid"})
    monkeypatch.setattr(accounts, "whoami", switch)
    assert invoke(monkeypatch, "whoami", "--switch", "2", "--json") == 0
    switch.assert_called_once_with(switch="2")
    assert json.loads(capsys.readouterr().out)["data"]["username"] == "alice"


def test_handbook_does_not_replace_user_document(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert invoke(monkeypatch, "handbook") == 0
    path = tmp_path / "openi-cli-handbook.md"
    assert "task remote kernel run" in path.read_text()
    path.write_text("keep my notes")
    assert invoke(monkeypatch, "handbook") == 1
    assert path.read_text() == "keep my notes"
