import pytest

from openi_bridge import task_leases


@pytest.fixture
def isolated_task_leases(monkeypatch, tmp_path):
    monkeypatch.setattr(task_leases, "token_file", lambda: tmp_path / "openi" / "token.json")
