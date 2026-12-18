import json
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "products.json"

Product = dict[str, Any]


def _load_products(path: Path) -> dict[str, Product]:
    with path.open(encoding="utf-8") as f:
        products: list[Product] = json.load(f)
    return {p["id"]: p for p in products}


# Loaded once at import; edits to the file need a restart.
_PRODUCTS_BY_ID = _load_products(DATA_PATH)


def get_all_products() -> list[Product]:
    return list(_PRODUCTS_BY_ID.values())


def get_product(product_id: str) -> Product | None:
    return _PRODUCTS_BY_ID.get(product_id)
