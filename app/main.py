from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from psycopg_pool import ConnectionPool

from app import repository
from app.cache import ProductCache, create_cache
from app.config import get_settings
from app.db import create_pool
from app.models import Product, ProductUpdate


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    pool = create_pool(settings)
    pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
    app.state.pool = pool
    app.state.cache = create_cache(settings)
    yield
    app.state.cache.close()
    pool.close()


app = FastAPI(title="Retail Search Platform", lifespan=lifespan)


# async because they do no I/O: FastAPI runs sync dependencies in a thread pool, which costs ~0.2 ms each.
async def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


async def get_cache(request: Request) -> ProductCache:
    return request.app.state.cache


Pool = Annotated[ConnectionPool, Depends(get_pool)]
Cache = Annotated[ProductCache, Depends(get_cache)]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Product not found"}}


def not_found(product_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Product {product_id} not found")


@app.get("/products")
def list_products(pool: Pool) -> list[Product]:
    return repository.get_all_products(pool)


@app.get("/products/{product_id}", response_model=Product, responses=NOT_FOUND)
def read_product(product_id: str, pool: Pool, cache: Cache, response: Response) -> Product | Response:
    cached = cache.get_json(product_id)
    if cached is not None:
        # Already valid JSON written by cache.set: skip parsing, validating and re-serializing.
        return Response(content=cached, media_type="application/json", headers={"X-Cache": "HIT"})

    product = repository.get_product(pool, product_id)
    if product is None:
        raise not_found(product_id)
    cache.set(product)
    response.headers["X-Cache"] = "MISS" if cache.enabled else "BYPASS"
    return product


@app.patch("/products/{product_id}", responses=NOT_FOUND)
def update_product(product_id: str, update: ProductUpdate, pool: Pool, cache: Cache) -> Product:
    product = repository.update_product(pool, product_id, update)
    if product is None:
        raise not_found(product_id)
    # Invalidate only after the database commit, so the next read can't re-cache old data.
    cache.delete([product_id])
    return product
