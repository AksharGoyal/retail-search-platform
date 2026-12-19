import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from elasticsearch import Elasticsearch
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from psycopg_pool import ConnectionPool

from app import repository, search
from app.cache import ProductCache, create_cache
from app.config import Settings, get_settings
from app.db import create_pool
from app.models import Product, ProductUpdate

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    pool = create_pool(settings)
    pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
    app.state.pool = pool
    app.state.cache = create_cache(settings)
    app.state.search = search.create_client(settings)
    yield
    if app.state.search is not None:
        app.state.search.close()
    app.state.cache.close()
    pool.close()


app = FastAPI(title="Retail Search Platform", lifespan=lifespan)


# async because they do no I/O: FastAPI runs sync dependencies in a thread pool, which costs ~0.2 ms each.
async def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


async def get_cache(request: Request) -> ProductCache:
    return request.app.state.cache


async def get_search(request: Request) -> Elasticsearch | None:
    return request.app.state.search


async def get_app_settings() -> Settings:
    return get_settings()


Pool = Annotated[ConnectionPool, Depends(get_pool)]
Cache = Annotated[ProductCache, Depends(get_cache)]
SearchClient = Annotated[Elasticsearch | None, Depends(get_search)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]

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
def update_product(
    product_id: str, update: ProductUpdate, pool: Pool, cache: Cache, es: SearchClient, settings: AppSettings
) -> Product:
    product = repository.update_product(pool, product_id, update)
    if product is None:
        raise not_found(product_id)
    # Invalidate only after the database commit, so the next read can't re-cache old data.
    cache.delete([product_id])
    if es is not None:
        try:
            search.index_product(es, settings.search_index, product)
        except search.SearchError:
            # Postgres already has the change; search shows the old values until the next full re-index.
            logger.exception("search index update failed for %s", product_id)
    return product


SEARCH_UNAVAILABLE: dict[int | str, dict[str, Any]] = {503: {"description": "Search is not configured or unavailable"}}


@app.get("/search", responses=SEARCH_UNAVAILABLE)
def search_products(
    es: SearchClient,
    settings: AppSettings,
    q: Annotated[str, Query(min_length=1, max_length=200, description="Search text")],
    category: Annotated[str | None, Query(description="Exact category, e.g. Footwear")] = None,
    in_stock: Annotated[bool, Query(description="Only products with stock > 0")] = False,
    size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> search.SearchResults:
    query = q.strip()
    if not query:
        raise HTTPException(status_code=422, detail="q must contain non-whitespace text")
    if es is None:
        raise HTTPException(status_code=503, detail="Search is not configured")
    try:
        return search.search_products(es, settings.search_index, query, category, in_stock, size)
    except search.SearchError:
        logger.exception("search failed for %r", query)
        raise HTTPException(status_code=503, detail="Search is temporarily unavailable") from None
