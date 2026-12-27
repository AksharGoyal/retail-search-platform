import argparse
import csv
import logging
import time
from collections import Counter
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from elasticsearch import Elasticsearch
from psycopg.rows import class_row
from pydantic import ValidationError

from app import search, wands
from app.cache import create_cache
from app.config import ROOT, Settings, get_settings
from app.embeddings import load_embedder
from app.logs import configure_logging
from app.models import Product

# Part of the code, not configuration: the schema ships with this version of the app.
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
BULK_TIMEOUT_SECONDS = 120

logger = logging.getLogger(__name__)

UPSERT_SQL = """
INSERT INTO products (id, name, description, category, brand, price, stock)
VALUES (%(id)s, %(name)s, %(description)s, %(category)s, %(brand)s, %(price)s, %(stock)s)
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    description = EXCLUDED.description,
    category = EXCLUDED.category,
    brand = EXCLUDED.brand,
    price = EXCLUDED.price,
    stock = EXCLUDED.stock,
    updated_at = now()
"""


def read_products(path: Path) -> list[Product]:
    """Validate every CSV row; raise one error listing all bad rows."""
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    products: list[Product] = []
    errors: list[str] = []
    # Line 1 is the header, so data rows start at line 2.
    for line, row in enumerate(rows, start=2):
        try:
            products.append(Product.model_validate(row))
        except ValidationError as e:
            fields = ", ".join(str(err["loc"][0]) for err in e.errors() if err["loc"])
            errors.append(f"line {line}: invalid {fields or 'row'}")

    counts = Counter(p.id for p in products)
    duplicates = sorted(i for i, n in counts.items() if n > 1)
    if duplicates:
        errors.append(f"duplicate ids: {', '.join(duplicates)}")
    if errors:
        raise ValueError(f"{path.name} rejected: " + "; ".join(errors))
    return products


def apply_schema(conn: psycopg.Connection) -> None:
    # psycopg only accepts literal SQL, to block injection. This file ships with the code, so it's trusted.
    schema = cast(LiteralString, SCHEMA_PATH.read_text(encoding="utf-8"))
    conn.execute(schema)


def upsert_products(conn: psycopg.Connection, products: list[Product]) -> int:
    with conn.cursor() as cur:
        cur.executemany(UPSERT_SQL, [p.model_dump() for p in products])
    return len(products)


def delete_missing_rows(conn: psycopg.Connection, keep_ids: list[str]) -> list[str]:
    """The CSV is a full snapshot: products no longer in it are removed."""
    rows = conn.execute("DELETE FROM products WHERE NOT (id = ANY(%s)) RETURNING id", (keep_ids,)).fetchall()
    return [row[0] for row in rows]


def catalog_key(path: Path, settings: Settings) -> str:
    """Identifies a load: the same file indexed the same way gives the same key."""
    model = settings.embedding_model if settings.semantic_search_enabled else "none"
    index = settings.search_index if settings.elasticsearch_url is not None else "none"
    return f"sha256={wands.sha256(path)};model={model};index={index}"


def already_loaded(conn: psycopg.Connection, es: Elasticsearch | None, key: str, index: str) -> bool:
    """True only if the last load used this key AND both stores still hold that many products."""
    row = conn.execute("SELECT products FROM catalog_state WHERE source_key = %s", (key,)).fetchone()
    if row is None:
        return False
    expected = row[0]
    # Counts catch a wiped volume, a truncated table or a deleted index since the last load.
    in_db = conn.execute("SELECT count(*) FROM products").fetchone()
    in_index = search.count_documents(es, index) if es is not None else expected
    return in_db is not None and in_db[0] == expected and in_index == expected


def record_load(conn: psycopg.Connection, key: str, count: int) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM catalog_state")
        conn.execute("INSERT INTO catalog_state (source_key, products) VALUES (%s, %s)", (key, count))


def resolve_csv(settings: Settings, override: Path | None) -> Path:
    if override is not None:
        return override
    if settings.catalog_source == "wands":
        return wands.prepare(settings.wands_dir)
    return settings.catalog_csv


def sync_postgres(settings: Settings, products: list[Product]) -> tuple[int, list[str]]:
    """Upsert every product and delete the rest, in one transaction: all of it commits, or none of it."""
    with psycopg.connect(str(settings.database_url)) as conn:
        count = upsert_products(conn, products)
        removed = delete_missing_rows(conn, [p.id for p in products])
        # Same transaction: from here until record_load, no catalog counts as loaded. The full re-index
        # that follows also covers every pending product.
        conn.execute("DELETE FROM catalog_state")
        conn.execute("DELETE FROM search_pending")
    return count, removed


def sync_search(settings: Settings, es: Elasticsearch, products: list[Product]) -> None:
    """Postgres is the source of truth; the search index is a copy rebuilt from it."""
    embedder = (
        load_embedder(settings.embedding_model, settings.embedding_device) if settings.semantic_search_enabled else None
    )
    search.ensure_index(es, settings.search_index, embedder.dims if embedder else None)

    def progress(done: int) -> None:
        if done % 5000 < 500 or done == len(products):
            logger.info("indexed %d/%d", done, len(products))

    indexed = search.index_products(es, settings.search_index, products, embedder, refresh=True, progress=progress)
    stale = search.delete_missing(es, settings.search_index, {p.id for p in products})
    model = embedder.model_name if embedder else "no"
    logger.info("indexed %d products into Elasticsearch with %s vectors, removed %d", indexed, model, stale)


def repair_search(settings: Settings, conn: psycopg.Connection, es: Elasticsearch) -> int:
    """Re-index products whose search update failed, using their current rows, so price edits are kept."""
    # Read before the products: an update that fails while this runs gets a later mark and stays pending.
    row = conn.execute("SELECT max(marked_at) FROM search_pending").fetchone()
    if row is None or row[0] is None:
        return 0
    with conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock"
            " FROM products JOIN search_pending ON product_id = id WHERE marked_at <= %s",
            row,
        )
        products = cur.fetchall()
    embedder = (
        load_embedder(settings.embedding_model, settings.embedding_device) if settings.semantic_search_enabled else None
    )
    count = search.index_products(es, settings.search_index, products, embedder, refresh=True)
    conn.execute("DELETE FROM search_pending WHERE marked_at <= %s", row)
    return count


def load(settings: Settings, path: Path, es: Elasticsearch | None, force: bool) -> None:
    key = catalog_key(path, settings)
    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        apply_schema(conn)
        if not force and already_loaded(conn, es, key, settings.search_index):
            logger.info("%s already loaded, skipping (use --force to reload)", path.name)
            if es is not None and (repaired := repair_search(settings, conn, es)):
                logger.info("re-indexed %d products whose search update had failed", repaired)
            return

    started = time.perf_counter()
    products = read_products(path)
    count, removed = sync_postgres(settings, products)
    # After commit: drop cached copies so readers don't see pre-load prices until TTL expiry.
    cache = create_cache(settings)
    cache.delete([*(p.id for p in products), *removed])
    cache.close()
    logger.info("loaded %d products into Postgres, removed %d no longer in %s", count, len(removed), path.name)

    if es is not None:
        sync_search(settings, es, products)
    # Recorded last: a load that fails halfway is retried in full next time.
    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        record_load(conn, key, count)
    logger.info("done in %.1f s", time.perf_counter() - started)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    parser = argparse.ArgumentParser(
        description="Validate a product CSV, sync it into Postgres and index it for search."
    )
    parser.add_argument("--csv", type=Path, help="CSV file to load (default: from CATALOG_SOURCE)")
    parser.add_argument("--force", action="store_true", help="reload even if this catalog is already loaded")
    args = parser.parse_args()

    es = search.create_client(settings)
    try:
        # Bulk requests with vectors take far longer than a search; the API's short timeout would cut them off.
        bulk_es = es.options(request_timeout=BULK_TIMEOUT_SECONDS) if es is not None else None
        load(settings, resolve_csv(settings, args.csv), bulk_es, args.force)
    finally:
        if es is not None:
            es.close()


if __name__ == "__main__":
    main()
