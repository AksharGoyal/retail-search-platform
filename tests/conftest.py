from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from redis import Redis

from app.config import Settings, get_settings
from app.loader import apply_schema, read_products, upsert_products
from app.main import app


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def db(settings: Settings) -> Iterator[psycopg.Connection]:
    """Fresh products table loaded from the catalog CSV for each test."""
    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        apply_schema(conn)
        conn.execute("TRUNCATE products")
        upsert_products(conn, read_products(settings.catalog_csv))
        yield conn


@pytest.fixture
def redis_client(settings: Settings) -> Iterator[Redis]:
    if settings.redis_url is None:
        pytest.skip("REDIS_URL not set")
    client = Redis.from_url(str(settings.redis_url))
    client.flushdb()
    yield client
    client.close()


@pytest.fixture
def client(db: psycopg.Connection, settings: Settings) -> Iterator[TestClient]:
    # The database is reset per test, so the cache must be too, or old entries leak between tests.
    if settings.redis_url is not None:
        with Redis.from_url(str(settings.redis_url)) as r:
            r.flushdb()
    # Context manager runs the app's lifespan, which opens the pool and cache.
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
