import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from elasticsearch import Elasticsearch
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from psycopg_pool import ConnectionPool

from app import assistant, repository, search
from app.assistant import LLM, AssistantAnswer, AssistantQuestion, create_llm
from app.auth import require_admin
from app.cache import ProductCache, create_cache
from app.config import Settings, get_settings
from app.db import create_pool
from app.embeddings import Embedder, load_embedder
from app.models import Product, ProductPage, ProductUpdate
from app.ratelimit import RateLimiter, client_key, create_rate_limiter

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    pool = create_pool(settings)
    pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
    app.state.pool = pool
    app.state.cache = create_cache(settings)
    app.state.rate_limiter = create_rate_limiter(settings, "search", settings.search_rate_limit_per_minute)
    app.state.assistant_limiter = create_rate_limiter(settings, "assistant", settings.assistant_rate_limit_per_minute)
    app.state.llm = create_llm(settings)
    app.state.search = search.create_client(settings)
    app.state.embedder = start_embedder(settings) if app.state.search is not None else None
    yield
    if app.state.search is not None:
        app.state.search.close()
    app.state.cache.close()
    app.state.rate_limiter.close()
    app.state.assistant_limiter.close()
    pool.close()


def start_embedder(settings: Settings) -> Embedder | None:
    if not settings.semantic_search_enabled:
        return None
    try:
        return load_embedder(settings.embedding_model, settings.embedding_device)
    except Exception:
        # Keyword search still works without the model; semantic and hybrid return 503.
        logger.exception("could not load embedding model %s", settings.embedding_model)
        return None


app = FastAPI(title="Retail Search Platform", lifespan=lifespan)


# async because they do no I/O: FastAPI runs sync dependencies in a thread pool, which costs ~0.2 ms each.
async def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


async def get_cache(request: Request) -> ProductCache:
    return request.app.state.cache


async def get_search(request: Request) -> Elasticsearch | None:
    return request.app.state.search


async def get_embedder(request: Request) -> Embedder | None:
    return request.app.state.embedder


async def get_rate_limiter(request: Request) -> RateLimiter:
    return request.app.state.rate_limiter


async def get_assistant_limiter(request: Request) -> RateLimiter:
    return request.app.state.assistant_limiter


async def get_llm(request: Request) -> LLM | None:
    return request.app.state.llm


async def get_app_settings() -> Settings:
    return get_settings()


Pool = Annotated[ConnectionPool, Depends(get_pool)]
Cache = Annotated[ProductCache, Depends(get_cache)]
SearchClient = Annotated[Elasticsearch | None, Depends(get_search)]
EmbedderDep = Annotated[Embedder | None, Depends(get_embedder)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]

NOT_FOUND: dict[int | str, dict[str, Any]] = {404: {"description": "Product not found"}}


def not_found(product_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Product {product_id} not found")


@app.get("/products")
def list_products(
    pool: Pool,
    after: Annotated[str | None, Query(description="Return products with an ID after this one")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ProductPage:
    # Fetch one extra row to know whether another page exists, without a separate COUNT.
    rows = repository.get_products_page(pool, after, limit + 1)
    items = rows[:limit]
    return ProductPage(items=items, next_after=items[-1].id if len(rows) > limit else None)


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


@app.patch(
    "/products/{product_id}",
    responses={**NOT_FOUND, 401: {"description": "Missing or invalid X-API-Key"}},
    dependencies=[Depends(require_admin)],
)
def update_product(
    product_id: str,
    update: ProductUpdate,
    pool: Pool,
    cache: Cache,
    es: SearchClient,
    embedder: EmbedderDep,
    settings: AppSettings,
) -> Product:
    product = repository.update_product(pool, product_id, update)
    if product is None:
        raise not_found(product_id)
    # Invalidate only after the database commit, so the next read can't re-cache old data.
    cache.delete([product_id])
    if es is not None:
        try:
            search.index_product(es, settings.search_index, product, embedder)
        except search.SearchError:
            # Postgres already has the change; search shows the old values until the next full re-index.
            logger.exception("search index update failed for %s", product_id)
    return product


SEARCH_UNAVAILABLE: dict[int | str, dict[str, Any]] = {
    429: {"description": "Too many searches from this client; retry after Retry-After seconds"},
    503: {"description": "Search is not configured or unavailable"},
}


def enforce_limit(limiter: RateLimiter, request: Request, response: Response, what: str) -> None:
    if not limiter.enabled:
        return
    decision = limiter.hit(client_key(request))
    headers = {"X-RateLimit-Limit": str(decision.limit), "X-RateLimit-Remaining": str(decision.remaining)}
    if not decision.allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: {decision.limit} {what} per minute",
            headers={**headers, "Retry-After": str(decision.retry_after)},
        )
    response.headers.update(headers)


def limit_search(
    request: Request, response: Response, limiter: Annotated[RateLimiter, Depends(get_rate_limiter)]
) -> None:
    # Search is the expensive endpoint (embedding + kNN), so it's the one worth protecting.
    enforce_limit(limiter, request, response, "searches")


def limit_assistant(
    request: Request, response: Response, limiter: Annotated[RateLimiter, Depends(get_assistant_limiter)]
) -> None:
    enforce_limit(limiter, request, response, "questions")


@app.get("/search", responses=SEARCH_UNAVAILABLE, dependencies=[Depends(limit_search)])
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
    query = q.strip()
    if not query:
        raise HTTPException(status_code=422, detail="q must contain non-whitespace text")
    if es is None:
        raise HTTPException(status_code=503, detail="Search is not configured")
    index = settings.search_index
    try:
        if mode == "keyword":
            return search.search_products(es, index, query, category, in_stock, size)
        if embedder is None:
            raise HTTPException(status_code=503, detail="Semantic search is not available")
        if mode == "semantic":
            return search.semantic_search(
                es, index, embedder, query, category, in_stock, size, settings.semantic_min_similarity
            )
        return search.hybrid_search(
            es,
            index,
            embedder,
            query,
            category,
            in_stock,
            size,
            settings.semantic_min_similarity,
            settings.hybrid_candidates,
            settings.rrf_k,
        )
    except search.SearchError:
        logger.exception("%s search failed for %r", mode, query)
        raise HTTPException(status_code=503, detail="Search is temporarily unavailable") from None


ASSISTANT_ERRORS: dict[int | str, dict[str, Any]] = {
    429: {"description": "Too many questions from this client; retry after Retry-After seconds"},
    503: {"description": "Search or the language model is not configured or unavailable"},
}


@app.post("/assistant", responses=ASSISTANT_ERRORS, dependencies=[Depends(limit_assistant)])
def ask_assistant(
    body: AssistantQuestion,
    es: SearchClient,
    embedder: EmbedderDep,
    llm: Annotated[LLM | None, Depends(get_llm)],
    pool: Pool,
    settings: AppSettings,
) -> AssistantAnswer:
    question = body.question.strip()
    if not question:
        raise HTTPException(status_code=422, detail="question must contain non-whitespace text")
    if es is None or embedder is None or llm is None:
        raise HTTPException(status_code=503, detail="Assistant is not configured")
    index = settings.search_index
    try:
        # Guardrail 1: refuse without calling the model unless some product is close in meaning
        # or has every word of the question in its name (brand and model names).
        closest = search.semantic_search(
            es, index, embedder, question, size=1, min_similarity=settings.assistant_min_similarity
        )
        if not closest.results and not search.has_name_match(es, index, question):
            return assistant.refuse(question)
        # Only in-stock products: the assistant shouldn't recommend something the shopper can't buy.
        hits = search.hybrid_search(
            es,
            index,
            embedder,
            question,
            in_stock=True,
            size=settings.assistant_context_size,
            min_similarity=settings.semantic_min_similarity,
            candidates=settings.hybrid_candidates,
            rrf_k=settings.rrf_k,
        )
    except search.SearchError:
        logger.exception("assistant retrieval failed for %r", question)
        raise HTTPException(status_code=503, detail="Search is temporarily unavailable") from None
    # The index can lag behind writes: the model sees, and the response returns, current database rows.
    products = repository.get_products_by_ids(pool, [hit.product.id for hit in hits.results])
    try:
        return assistant.recommend(llm, question, products)
    except assistant.LLMError:
        logger.exception("assistant model call failed for %r", question)
        raise HTTPException(status_code=503, detail="Assistant is temporarily unavailable") from None
