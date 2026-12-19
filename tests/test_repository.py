import json

import pytest
from pydantic import ValidationError

from app.repository import load_products

VALID = {
    "id": "T1",
    "name": "Test Mug",
    "description": "Ceramic mug",
    "category": "Kitchen",
    "brand": "Testco",
    "price": 9.99,
    "stock": 5,
}


def write_catalog(tmp_path, products):
    path = tmp_path / "products.json"
    path.write_text(json.dumps(products), encoding="utf-8")
    return path


def test_load_valid_catalog_indexes_by_id(tmp_path):
    products = load_products(write_catalog(tmp_path, [VALID]))

    assert list(products) == ["T1"]
    assert products["T1"].price == 9.99


@pytest.mark.parametrize(
    "bad_field",
    [
        {"price": -1},
        {"price": 0},
        {"stock": -3},
        {"name": ""},
        {"price": "free"},
        {"discount": 10},
    ],
)
def test_invalid_product_is_rejected(tmp_path, bad_field):
    path = write_catalog(tmp_path, [{**VALID, **bad_field}])

    with pytest.raises(ValidationError):
        load_products(path)


def test_missing_field_is_rejected(tmp_path):
    product = {k: v for k, v in VALID.items() if k != "price"}

    with pytest.raises(ValidationError):
        load_products(write_catalog(tmp_path, [product]))


def test_duplicate_ids_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="Duplicate"):
        load_products(write_catalog(tmp_path, [VALID, VALID]))
