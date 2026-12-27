from psycopg.rows import class_row
from psycopg_pool import ConnectionPool

from app.models import Product, ProductUpdate


def get_products_page(pool: ConnectionPool, after: str | None, limit: int) -> list[Product]:
    """Keyset pagination: rows after the last ID seen, using the primary key index.

    OFFSET would make Postgres read and skip every earlier row, so deep pages get slower; this doesn't.
    """
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock"
            " FROM products WHERE %(after)s::text IS NULL OR id > %(after)s"
            " ORDER BY id LIMIT %(limit)s",
            {"after": after, "limit": limit},
        )
        return cur.fetchall()


def get_products_by_ids(pool: ConnectionPool, product_ids: list[str]) -> list[Product]:
    """Current rows for these IDs, in the order given; IDs not in the database are skipped."""
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock FROM products WHERE id = ANY(%s)",
            (product_ids,),
        )
        found = {p.id: p for p in cur.fetchall()}
    return [found[i] for i in product_ids if i in found]


def get_product(pool: ConnectionPool, product_id: str) -> Product | None:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock FROM products WHERE id = %s",
            (product_id,),
        )
        return cur.fetchone()


def update_product(pool: ConnectionPool, product_id: str, update: ProductUpdate) -> Product | None:
    # COALESCE keeps the current value for any field left out of the update.
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "UPDATE products"
            " SET price = COALESCE(%(price)s, price),"
            "     stock = COALESCE(%(stock)s, stock),"
            "     updated_at = now()"
            " WHERE id = %(id)s"
            " RETURNING id, name, description, category, brand, price, stock",
            {"id": product_id, "price": update.price, "stock": update.stock},
        )
        return cur.fetchone()


def mark_search_pending(pool: ConnectionPool, product_id: str) -> None:
    """Remember that search holds old values for this product, so the loader can re-index it."""
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO search_pending (product_id) VALUES (%s)"
            " ON CONFLICT (product_id) DO UPDATE SET marked_at = now()",
            (product_id,),
        )
