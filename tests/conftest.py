from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from elasticsearch import Elasticsearch
from redis import Redis

from app import search
from app.config import Settings, get_settings
from app.embeddings import Embedder, load_embedder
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
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
