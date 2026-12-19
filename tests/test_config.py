import pytest
from pydantic import ValidationError

from app.config import load_settings

URL = "postgresql://user:pass@localhost:5432/db"


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    # Run from an empty folder so a developer's local .env can't affect these tests.
    monkeypatch.chdir(tmp_path)
    for name in ("DATABASE_URL", "REDIS_URL", "DB_POOL_MIN_SIZE", "DB_POOL_MAX_SIZE"):
        monkeypatch.delenv(name, raising=False)


def test_database_url_is_required():
    with pytest.raises(ValidationError, match="database_url"):
        load_settings()


def test_reads_values_from_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "20")

    settings = load_settings()

    assert str(settings.database_url) == URL
    assert settings.db_pool_max_size == 20
    assert settings.db_pool_min_size == 1
    assert settings.redis_url is None


def test_rejects_non_postgres_url(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://user:pass@localhost/db")

    with pytest.raises(ValidationError):
        load_settings()


def test_rejects_pool_max_below_min(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("DB_POOL_MIN_SIZE", "5")
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "2")

    with pytest.raises(ValidationError, match="DB_POOL_MAX_SIZE"):
        load_settings()
