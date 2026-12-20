import csv

import psycopg
import pytest

from app.loader import already_loaded, catalog_key, delete_missing_rows, read_products, record_load, upsert_products
from app.models import Product

VALID = {
    "id": "T1",
    "name": "Test Mug",
    "description": "Ceramic mug",
    "category": "Kitchen",
    "brand": "Testco",
    "price": "9.99",
    "stock": "5",
}


def write_csv(tmp_path, rows, fieldnames=None):
    path = tmp_path / "products.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames or list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def count_rows(conn):
    return conn.execute("SELECT count(*) FROM products").fetchone()[0]


# --- CSV validation (no database needed) ---


def test_read_valid_csv(tmp_path):
    products = read_products(write_csv(tmp_path, [VALID]))

    assert products == [Product.model_validate(VALID)]
    assert products[0].price == 9.99


@pytest.mark.parametrize(
    "bad_field",
    [{"price": "-1"}, {"price": "0"}, {"price": "free"}, {"stock": "-3"}, {"name": ""}],
)
def test_invalid_row_is_rejected(tmp_path, bad_field):
    path = write_csv(tmp_path, [{**VALID, **bad_field}])

    with pytest.raises(ValueError, match="line 2: invalid"):
        read_products(path)


def test_unknown_column_is_rejected(tmp_path):
    path = write_csv(tmp_path, [{**VALID, "discount": "10"}])

    with pytest.raises(ValueError, match="discount"):
        read_products(path)


def test_all_bad_rows_are_reported_together(tmp_path):
    rows = [VALID, {**VALID, "id": "T2", "price": "-1"}, {**VALID, "id": "T3", "stock": "x"}]

    with pytest.raises(ValueError, match="line 3: invalid price; line 4: invalid stock"):
        read_products(write_csv(tmp_path, rows))


def test_duplicate_ids_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="duplicate ids: T1"):
        read_products(write_csv(tmp_path, [VALID, VALID]))


# --- Loading into Postgres ---


def test_loading_twice_is_idempotent(db, settings):
    upsert_products(db, read_products(settings.catalog_csv))

    assert count_rows(db) == 15


def test_upsert_updates_existing_product(db):
    changed = Product.model_validate({**VALID, "id": "P001", "price": "99.00"})

    upsert_products(db, [changed])

    assert count_rows(db) == 15
    price = db.execute("SELECT price FROM products WHERE id = 'P001'").fetchone()[0]
    assert float(price) == 99.0


def test_database_rejects_negative_price(db):
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO products (id, name, description, category, brand, price, stock)"
            " VALUES ('BAD', 'Bad', '', 'X', 'X', -5, 1)"
        )


# --- Catalog sync ---


def test_rows_missing_from_snapshot_are_deleted(db):
    removed = delete_missing_rows(db, ["P001", "P002"])

    assert sorted(removed) == [f"P{i:03d}" for i in range(3, 16)]
    assert count_rows(db) == 2


def test_already_loaded_needs_same_key_and_full_table(db, settings):
    key = catalog_key(settings.catalog_csv, settings)
    assert not already_loaded(db, None, key, settings.search_index)

    record_load(db, key, 15)
    assert already_loaded(db, None, key, settings.search_index)
    assert not already_loaded(db, None, "other-file", settings.search_index)

    # A truncated or partly deleted table forces a reload even with the same file.
    db.execute("DELETE FROM products WHERE id = 'P001'")
    assert not already_loaded(db, None, key, settings.search_index)


def test_catalog_key_changes_with_file_contents(tmp_path, settings):
    first = catalog_key(write_csv(tmp_path, [VALID]), settings)
    second = catalog_key(write_csv(tmp_path, [{**VALID, "price": "10.99"}]), settings)

    assert first != second
