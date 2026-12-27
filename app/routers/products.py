import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app import repository, search
from app.auth import require_admin
from app.dependencies import AppSettings, Cache, EmbedderDep, Pool, SearchClient
from app.models import Product, ProductId, ProductPage, ProductUpdate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/products", tags=["products"])

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Product not found"}}


def not_found(product_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Product {product_id} not found")


@router.get("")
def list_products(
    pool: Pool,
    after: Annotated[ProductId | None, Query(description="Return products with an ID after this one")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ProductPage:
    # Fetch one extra row to know whether another page exists, without a separate COUNT.
    rows = repository.get_products_page(pool, after, limit + 1)
    items = rows[:limit]
    return ProductPage(items=items, next_after=items[-1].id if len(rows) > limit else None)


@router.get("/{product_id}", response_model=Product, responses=NOT_FOUND)
def read_product(product_id: ProductId, pool: Pool, cache: Cache, response: Response) -> Product | Response:
    if (cached := cache.get_json(product_id)) is not None:
        # Already valid JSON written by cache.set: skip parsing, validating and re-serializing.
        return Response(content=cached, media_type="application/json", headers={"X-Cache": "HIT"})

    if (product := repository.get_product(pool, product_id)) is None:
        raise not_found(product_id)
    cache.set(product)
    response.headers["X-Cache"] = "MISS" if cache.enabled else "BYPASS"
    return product


@router.patch(
    "/{product_id}",
    responses={**NOT_FOUND, 401: {"description": "Missing or invalid X-API-Key"}},
    dependencies=[Depends(require_admin)],
)
def update_product(
    product_id: ProductId,
    update: ProductUpdate,
    pool: Pool,
    cache: Cache,
    es: SearchClient,
    embedder: EmbedderDep,
    settings: AppSettings,
) -> Product:
    if (product := repository.update_product(pool, product_id, update)) is None:
        raise not_found(product_id)
    # Delete after the commit: deleting first would let a read re-cache the old row.
    # A read already in flight can still do so; the TTL bounds that.
    cache.delete([product_id])
    if es is not None:
        try:
            search.index_product(es, settings.search_index, product, embedder)
        except search.SearchError:
            # Postgres already has the change; search shows the old values until the next loader run.
            logger.exception("search index update failed for %s", product_id)
            repository.mark_search_pending(pool, product_id)
    return product
