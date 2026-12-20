import argparse
import csv
from collections import Counter
from pathlib import Path
from typing import LiteralString, cast

import psycopg
from pydantic import ValidationError

from app import search
from app.cache import create_cache
from app.config import ROOT, get_settings
from app.embeddings import load_embedder
from app.models import Product

# Part of the code, not configuration: the schema ships with this version of the app.
SCHEMA_PATH = ROOT / "sql" / "schema.sql"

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


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Validate a product CSV, upsert it into Postgres and index it for search.")
    parser.add_argument("--csv", type=Path, default=settings.catalog_csv, help="CSV file to load")
    args = parser.parse_args()

    products = read_products(args.csv)
    # One transaction: commits on success, rolls back everything on any error.
    with psycopg.connect(str(settings.database_url)) as conn:
        apply_schema(conn)
        count = upsert_products(conn, products)

    # After commit: drop cached copies so readers don't see pre-load prices until TTL expiry.
    cache = create_cache(settings)
    cache.delete(p.id for p in products)
    cache.close()
    print(f"Loaded {count} products into Postgres")

    # Postgres is the source of truth; the search index is a copy rebuilt from it.
    es = search.create_client(settings)
    if es is not None:
        embedder = (
            load_embedder(settings.embedding_model, settings.embedding_device)
            if settings.semantic_search_enabled
            else None
        )
        search.ensure_index(es, settings.search_index, embedder.dims if embedder else None)
        indexed = search.index_products(es, settings.search_index, products, embedder, refresh=True)
        es.close()
        vectors = f" with {embedder.model_name} vectors" if embedder else ""
        print(f"Indexed {indexed} products into Elasticsearch{vectors}")


if __name__ == "__main__":
    main()
