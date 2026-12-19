from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient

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
def client(db: psycopg.Connection) -> Iterator[TestClient]:
    # Context manager runs the app's lifespan, which opens the connection pool.
    with TestClient(app) as c:
        yield c
