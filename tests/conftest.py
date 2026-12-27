import os
from collections.abc import Iterator
from urllib.parse import urlsplit

import psycopg
import pytest
from elasticsearch import Elasticsearch
from fastapi.testclient import TestClient
from redis import Redis

from app import search
from app.config import Settings, get_settings, load_settings
from app.embeddings import Embedder, load_embedder
from app.loader import apply_schema, read_products, upsert_products
from app.main import app

TEST_DATABASE = "retail_test"
TEST_INDEX = "products_test"
TEST_REDIS_DB = 15
TEST_ADMIN_KEY = "test-admin-key"


def with_path(url: str, path: str) -> str:
    return urlsplit(url)._replace(path=path).geturl()


def use_test_targets() -> None:
    """Point tests at their own database, index and Redis DB, so they never wipe the dev catalog."""
    base = load_settings()
    try:
        with psycopg.connect(str(base.database_url), autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DATABASE,)).fetchone()
            if not exists:
                conn.execute(f"CREATE DATABASE {TEST_DATABASE}")
    except psycopg.OperationalError:
        pass  # Postgres is down: unit tests still run, database tests fail with a clear connection error.
    os.environ["DATABASE_URL"] = with_path(str(base.database_url), f"/{TEST_DATABASE}")
    os.environ["SEARCH_INDEX"] = TEST_INDEX
    os.environ["CATALOG_SOURCE"] = "sample"
    os.environ["ADMIN_API_KEY"] = TEST_ADMIN_KEY
    # Never call a real, billed model from tests; assistant tests use a fake.
    os.environ["LLM_PROVIDER"] = "api"
    os.environ["LLM_API_KEY"] = ""
    if base.redis_url is not None:
        os.environ["REDIS_URL"] = with_path(str(base.redis_url), f"/{TEST_REDIS_DB}")
    get_settings.cache_clear()


use_test_targets()


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def db(settings: Settings) -> Iterator[psycopg.Connection]:
    """Fresh products table loaded from the catalog CSV for each test."""
    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        apply_schema(conn)
        conn.execute("TRUNCATE products, catalog_state, search_pending")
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


@pytest.fixture(scope="session")
def embedder() -> Embedder | None:
    """Loaded once per run; the app's lifespan reuses the same cached model."""
    settings = get_settings()
    if not settings.semantic_search_enabled:
        return None
    return load_embedder(settings.embedding_model, settings.embedding_device)


@pytest.fixture(scope="session")
def es_session(embedder: Embedder | None) -> Iterator[Elasticsearch]:
    """Recreate the index once per test run: creating one takes about a second."""
    settings = get_settings()
    if settings.elasticsearch_url is None:
        pytest.skip("ELASTICSEARCH_URL not set")
    es = Elasticsearch(str(settings.elasticsearch_url))
    es.options(ignore_status=404).indices.delete(index=settings.search_index)
    search.ensure_index(es, settings.search_index, embedder.dims if embedder else None)
    yield es
    es.close()


@pytest.fixture
def search_index(
    es_session: Elasticsearch, embedder: Embedder | None, settings: Settings, db: psycopg.Connection
) -> Elasticsearch:
    """Re-index the catalog before each test, overwriting any changes; searchable immediately."""
    products = read_products(settings.catalog_csv)
    search.index_products(es_session, settings.search_index, products, embedder, refresh=True)
    return es_session


@pytest.fixture
def client(db: psycopg.Connection, settings: Settings) -> Iterator[TestClient]:
    # The database is reset per test, so the cache must be too, or old entries leak between tests.
    if settings.redis_url is not None:
        with Redis.from_url(str(settings.redis_url)) as r:
            r.flushdb()
    # Context manager runs the app's lifespan, which opens the pool and cache.
    # Sends the admin key by default; auth tests make their own requests without it.
    with TestClient(app, headers={"X-API-Key": TEST_ADMIN_KEY}) as c:
        yield c
    app.dependency_overrides.clear()
