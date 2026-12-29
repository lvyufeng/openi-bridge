"""两个 CLI 的 --whoami 账号作用域离线测试。"""

import json

import pytest

from openi_bridge import auth, autopoint, exec_on_card

ENDPOINT = "https://openi.example"
CLIS = [
    (exec_on_card, ["--code", "print(1)", "--json"], "run_on_card"),
    (autopoint, ["--status", "--json"], "daily_status"),
]


def _write_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENI_TOKEN", raising=False)
    monkeypatch.delenv("OPENI_ENDPOINT", raising=False)
    path = tmp_path / ".openi" / "token.json"
    path.parent.mkdir()
    accounts = [
        {"username": "alice", "token": "alice-token", "endpoint": ENDPOINT},
        {"username": "bob", "token": "bob-token", "endpoint": ENDPOINT},
    ]
    path.write_text(json.dumps({
        "token": "default-token",
        "endpoint": ENDPOINT,
        "accounts": accounts,
    }))


@pytest.mark.parametrize("whoami, expected", [
    # The SDK inserts the legacy top-level token before both named accounts.
    ("alice", "alice-token"), ("2", "alice-token"), ("3", "bob-token"), (None, "default-token"),
])
@pytest.mark.parametrize("module, argv, body_attr", CLIS)
def test_main_scopes_selected_account(monkeypatch, tmp_path, module, argv, body_attr, whoami, expected):
    _write_accounts(tmp_path, monkeypatch)
    seen = []

    def body(client, *args, **kwargs):
        creds = auth.resolve_credentials()
        seen.append((client.creds.token, creds.token, creds.endpoint))
        return {"ok": True}

    monkeypatch.setattr(module, body_attr, body)
    extra = ["--whoami", whoami] if whoami else []
    assert module.main([*argv, *extra]) == 0
    assert seen == [(expected, expected, ENDPOINT)]
    creds = auth.resolve_credentials()
    assert (creds.token, creds.endpoint) == ("default-token", ENDPOINT)


@pytest.mark.parametrize("module, argv, body_attr", CLIS)
def test_unknown_whoami_exits_before_body(monkeypatch, tmp_path, module, argv, body_attr):
    _write_accounts(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(module, body_attr, lambda *a, **k: calls.append(a) or {"ok": True})
    with pytest.raises(SystemExit) as excinfo:
        module.main([*argv, "--whoami", "nobody"])
    assert excinfo.value.code == 2
    assert calls == []
    assert auth.resolve_credentials().token == "default-token"


@pytest.mark.parametrize("module, argv, body_attr", CLIS)
def test_body_value_error_is_not_swallowed(monkeypatch, tmp_path, module, argv, body_attr):
    _write_accounts(tmp_path, monkeypatch)

    def body(client, *args, **kwargs):
        raise ValueError("body failure")

    monkeypatch.setattr(module, body_attr, body)
    with pytest.raises(ValueError, match="body failure"):
        module.main([*argv, "--whoami", "alice"])
    assert auth.resolve_credentials().token == "default-token"
