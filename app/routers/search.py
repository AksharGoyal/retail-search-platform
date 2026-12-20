import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app import search
from app.dependencies import AppSettings, EmbedderDep, SearchClient, limit_search

logger = logging.getLogger(__name__)

router = APIRouter(tags=["search"])

SEARCH_ERRORS: dict[int | str, dict[str, Any]] = {
    429: {"description": "Too many searches from this client; retry after Retry-After seconds"},
    503: {"description": "Search is not configured or unavailable"},
}


@router.get("/search", responses=SEARCH_ERRORS, dependencies=[Depends(limit_search)])
def search_products(
    es: SearchClient,
    embedder: EmbedderDep,
    settings: AppSettings,
    q: Annotated[str, Query(min_length=1, max_length=200, description="Search text")],
    mode: Annotated[
        search.SearchMode,
        Query(description="keyword: BM25 on words. semantic: nearest vectors by meaning. hybrid: both, fused by rank."),
    ] = "keyword",
    category: Annotated[str | None, Query(description="Exact category, e.g. Footwear")] = None,
    in_stock: Annotated[bool, Query(description="Only products with stock > 0")] = False,
    size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> search.SearchResults:
    if not (query := q.strip()):
        raise HTTPException(status_code=422, detail="q must contain non-whitespace text")
    if es is None:
        raise HTTPException(status_code=503, detail="Search is not configured")
    index = settings.search_index
    try:
        if mode == "keyword":
            return search.search_products(es, index, query, category=category, in_stock=in_stock, size=size)
        if embedder is None:
            raise HTTPException(status_code=503, detail="Semantic search is not available")
        if mode == "semantic":
            return search.semantic_search(
                es,
                index,
                embedder,
                query,
                category=category,
                in_stock=in_stock,
                size=size,
                min_similarity=settings.semantic_min_similarity,
            )
        return search.hybrid_search(
            es,
            index,
            embedder,
            query,
            category=category,
            in_stock=in_stock,
            size=size,
            min_similarity=settings.semantic_min_similarity,
            candidates=settings.hybrid_candidates,
            rrf_k=settings.rrf_k,
        )
    except search.SearchError:
        logger.exception("%s search failed for %r", mode, query)
        raise HTTPException(status_code=503, detail="Search is temporarily unavailable") from None
