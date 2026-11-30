import pytest

import config


def test_missing_confirmation_secret_in_production_fails(monkeypatch):
    monkeypatch.setattr(config, "PNXT_CONFIRMATION_SECRET", "")
    monkeypatch.setattr(config, "DEV_MODE", False)
    monkeypatch.setenv("PNXT_ENV", "production")
    with pytest.raises(RuntimeError, match="PNXT_CONFIRMATION_SECRET"):
        config.confirmation_secret_for_runtime()


def test_dev_confirmation_secret_fallback_is_process_random(monkeypatch):
    monkeypatch.setattr(config, "PNXT_CONFIRMATION_SECRET", "")
    monkeypatch.setattr(config, "DEV_MODE", True)
    first = config.confirmation_secret_for_runtime()
    second = config.confirmation_secret_for_runtime()
    assert len(first.encode()) >= 32
    assert first == second
    assert first != "pointnxt-default-write-confirmation-secret-32b"
