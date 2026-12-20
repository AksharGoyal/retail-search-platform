import argparse
import csv
import time
from collections import Counter
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from elasticsearch import Elasticsearch
from pydantic import ValidationError

from app import search, wands
from app.cache import create_cache
from app.config import ROOT, Settings, get_settings
from app.embeddings import load_embedder
from app.models import Product

# Part of the code, not configuration: the schema ships with this version of the app.
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
BULK_TIMEOUT_SECONDS = 120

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
    return f"sha256={wands.sha256(path)};model={model};index={settings.search_index}"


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


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Validate a product CSV, sync it into Postgres and index it for search.")
    parser.add_argument("--csv", type=Path, help="CSV file to load (default: from CATALOG_SOURCE)")
    parser.add_argument("--force", action="store_true", help="reload even if this catalog is already loaded")
    args = parser.parse_args()

    path = resolve_csv(settings, args.csv)
    key = catalog_key(path, settings)
    es = search.create_client(settings)
    if es is not None:
        # Bulk requests with vectors take far longer than a search; the API's short timeout would cut them off.
        es = es.options(request_timeout=BULK_TIMEOUT_SECONDS)

    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        apply_schema(conn)
        if not args.force and already_loaded(conn, es, key, settings.search_index):
            print(f"{path.name} already loaded, skipping (use --force to reload)")
            if es is not None:
                es.close()
            return

    started = time.perf_counter()
    products = read_products(path)
    ids = [p.id for p in products]
    # One transaction: commits on success, rolls back everything on any error.
    with psycopg.connect(str(settings.database_url)) as conn:
        count = upsert_products(conn, products)
        removed = delete_missing_rows(conn, ids)

    # After commit: drop cached copies so readers don't see pre-load prices until TTL expiry.
    cache = create_cache(settings)
    cache.delete([*ids, *removed])
    cache.close()
    print(f"Loaded {count} products into Postgres, removed {len(removed)} no longer in {path.name}")

    # Postgres is the source of truth; the search index is a copy rebuilt from it.
    if es is not None:
        embedder = (
            load_embedder(settings.embedding_model, settings.embedding_device)
            if settings.semantic_search_enabled
            else None
        )
        search.ensure_index(es, settings.search_index, embedder.dims if embedder else None)

        def progress(done: int) -> None:
            if done % 5000 < 500 or done == len(products):
                print(f"  indexed {done}/{len(products)}", flush=True)

        indexed = search.index_products(es, settings.search_index, products, embedder, refresh=True, progress=progress)
        stale = search.delete_missing(es, settings.search_index, set(ids))
        es.close()
        vectors = f" with {embedder.model_name} vectors" if embedder else ""
        print(f"Indexed {indexed} products into Elasticsearch{vectors}, removed {stale}")

    # Recorded last: a load that fails halfway is retried in full next time.
    with psycopg.connect(str(settings.database_url), autocommit=True) as conn:
        record_load(conn, key, count)
    print(f"Done in {time.perf_counter() - started:.1f} s")


if __name__ == "__main__":
    main()
