from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from psycopg_pool import ConnectionPool

from app import repository
from app.config import get_settings
from app.db import create_pool
from app.models import Product


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    pool = create_pool(settings)
    pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
    app.state.pool = pool
    yield
    pool.close()


app = FastAPI(title="Retail Search Platform", lifespan=lifespan)


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


Pool = Annotated[ConnectionPool, Depends(get_pool)]


@app.get("/products")
def list_products(pool: Pool) -> list[Product]:
    return repository.get_all_products(pool)


@app.get("/products/{product_id}", responses={404: {"description": "Product not found"}})
def read_product(product_id: str, pool: Pool) -> Product:
    product = repository.get_product(pool, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
    return product
