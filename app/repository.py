from pathlib import Path

from pydantic import TypeAdapter

from app.models import Product

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "products.json"

_product_list = TypeAdapter(list[Product])


def load_products(path: Path) -> dict[str, Product]:
    """Validate every record and index by ID. Raises on bad data or duplicate IDs."""
    products = _product_list.validate_json(path.read_bytes())
    by_id = {p.id: p for p in products}
    if len(by_id) != len(products):
        raise ValueError(f"Duplicate product IDs in {path}")
    return by_id


# Loaded once at import, so bad data fails at startup; edits need a restart.
_PRODUCTS_BY_ID = load_products(DATA_PATH)


def get_all_products() -> list[Product]:
    return list(_PRODUCTS_BY_ID.values())


def get_product(product_id: str) -> Product | None:
    return _PRODUCTS_BY_ID.get(product_id)
