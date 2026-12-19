import pytest
from pydantic import ValidationError

from app.config import Settings

URL = "postgresql://user:pass@localhost:5432/db"


def make_settings(**overrides):
    # _env_file=None so a developer's local .env can't affect these tests.
    return Settings(_env_file=None, **overrides)


def test_database_url_is_required(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValidationError, match="database_url"):
        make_settings()


def test_reads_values_from_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "20")

    settings = make_settings()

    assert str(settings.database_url) == URL
    assert settings.db_pool_max_size == 20
    assert settings.db_pool_min_size == 1


def test_rejects_non_postgres_url():
    with pytest.raises(ValidationError):
        make_settings(database_url="mysql://user:pass@localhost/db")


def test_rejects_pool_max_below_min():
    with pytest.raises(ValidationError, match="DB_POOL_MAX_SIZE"):
        make_settings(database_url=URL, db_pool_min_size=5, db_pool_max_size=2)
