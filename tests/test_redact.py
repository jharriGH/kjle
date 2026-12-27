import pytest
from api.lib.redact import redact


def test_redacts_urls_env_and_pydantic_input(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "supersecretvalue123")
    s = redact("conn postgresql://postgres:hunter2pass@db.x.supabase.co:5432/postgres tok supersecretvalue123 input_value='postgresql://u:p@h'")
    assert "hunter2pass" not in s and "supersecretvalue123" not in s and "u:p@h" not in s


def test_settings_validation_error_hides_values(monkeypatch):
    from api.config import Settings, _load_settings
    monkeypatch.setenv("DATABASE_URL", "postgresql://postgres:TOPSECRETPW@host/db")
    monkeypatch.setenv("CORS_ORIGINS", "not-json")  # forces a validation error
    with pytest.raises(Exception) as ei:
        _load_settings()
    assert "TOPSECRETPW" not in str(ei.value)
