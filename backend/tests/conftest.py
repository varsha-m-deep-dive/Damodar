import pytest

from app import config


@pytest.fixture(autouse=True)
def _no_saved_state(monkeypatch):
    """Tests never read or write the database copies of results and history (persist.py)."""
    monkeypatch.setattr(config, "PERSIST_STATE", False)
