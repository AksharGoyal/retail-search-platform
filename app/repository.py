from psycopg.rows import class_row
from psycopg_pool import ConnectionPool

from app.models import Product, ProductUpdate


def get_all_products(pool: ConnectionPool) -> list[Product]:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock"
            " FROM products ORDER BY id"
        )
        return cur.fetchall()


def get_product(pool: ConnectionPool, product_id: str) -> Product | None:
    with pool.connection() as conn, conn.cursor(row_factory=class_row(Product)) as cur:
        cur.execute(
            "SELECT id, name, description, category, brand, price, stock"
            " FROM products WHERE id = %s",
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
