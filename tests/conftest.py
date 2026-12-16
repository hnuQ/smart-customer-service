import shutil

import pytest


@pytest.fixture(autouse=True)
def isolated_demo(tmp_path, monkeypatch):
    from backend.config import get_settings
    from backend.store import mock_store

    directory = tmp_path / "store"
    directory.mkdir()
    for seed in mock_store._DATA_DIR.glob("*.json"):
        shutil.copyfile(seed, directory / seed.name)
    monkeypatch.setattr(mock_store, "_DATA_DIR", directory)
    monkeypatch.setenv("MODEL_PROVIDER", "mock")
    monkeypatch.setenv("DEMO_AUTH_ENABLED", "true")
    monkeypatch.setenv("REFUND_APPROVAL_ENABLED", "false")
    monkeypatch.delenv("CHAT_REQUESTS_PER_MINUTE", raising=False)
    monkeypatch.delenv("CHAT_HISTORY_DAYS", raising=False)
    monkeypatch.delenv("FAQ_PATH", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
