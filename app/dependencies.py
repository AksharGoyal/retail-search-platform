"""Shared clients, created once at startup, and the FastAPI dependencies that hand them to routes."""

import logging
from dataclasses import dataclass
from typing import Annotated

from elasticsearch import Elasticsearch
from fastapi import Depends, HTTPException, Request, Response
from psycopg_pool import ConnectionPool

from app import search
from app.cache import ProductCache, create_cache
from app.config import Settings, get_settings
from app.db import create_pool
from app.embeddings import Embedder, load_embedder
from app.llm import LLM, create_llm
from app.ratelimit import RateLimiter, client_key, create_rate_limiter

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Services:
    """Everything the routes share. Typed, unlike FastAPI's app.state, so a typo is a type error."""

    pool: ConnectionPool
    cache: ProductCache
    search_limiter: RateLimiter
    assistant_limiter: RateLimiter
    search: Elasticsearch | None
    embedder: Embedder | None
    llm: LLM | None

    @classmethod
    def start(cls, settings: Settings) -> "Services":
        pool = create_pool(settings)
        pool.open(wait=True, timeout=settings.db_pool_timeout_seconds)
        es = search.create_client(settings)
        return cls(
            pool=pool,
            cache=create_cache(settings),
            search_limiter=create_rate_limiter(settings, "search", settings.search_rate_limit_per_minute),
            assistant_limiter=create_rate_limiter(settings, "assistant", settings.assistant_rate_limit_per_minute),
            search=es,
            embedder=start_embedder(settings) if es is not None else None,
            llm=create_llm(settings),
        )

    def close(self) -> None:
        if self.search is not None:
            self.search.close()
        self.cache.close()
        self.search_limiter.close()
        self.assistant_limiter.close()
        self.pool.close()


def start_embedder(settings: Settings) -> Embedder | None:
    if not settings.semantic_search_enabled:
        return None
    try:
        return load_embedder(settings.embedding_model, settings.embedding_device)
    except Exception:
        # Keyword search still works without the model; semantic and hybrid return 503.
        logger.exception("could not load embedding model %s", settings.embedding_model)
        return None


# async because they do no I/O: FastAPI runs sync dependencies in a thread pool, which costs ~0.2 ms each.
async def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


async def get_pool(services: ServicesDep) -> ConnectionPool:
    return services.pool


async def get_cache(services: ServicesDep) -> ProductCache:
    return services.cache


async def get_search(services: ServicesDep) -> Elasticsearch | None:
    return services.search


async def get_embedder(services: ServicesDep) -> Embedder | None:
    return services.embedder


async def get_rate_limiter(services: ServicesDep) -> RateLimiter:
    return services.search_limiter


async def get_assistant_limiter(services: ServicesDep) -> RateLimiter:
    return services.assistant_limiter


async def get_llm(services: ServicesDep) -> LLM | None:
    return services.llm


async def get_app_settings() -> Settings:
    return get_settings()


Pool = Annotated[ConnectionPool, Depends(get_pool)]
Cache = Annotated[ProductCache, Depends(get_cache)]
SearchClient = Annotated[Elasticsearch | None, Depends(get_search)]
EmbedderDep = Annotated[Embedder | None, Depends(get_embedder)]
LLMDep = Annotated[LLM | None, Depends(get_llm)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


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
    # Search is an expensive endpoint (embedding + kNN), so it's worth protecting.
    enforce_limit(limiter, request, response, "searches")


def limit_assistant(
    request: Request, response: Response, limiter: Annotated[RateLimiter, Depends(get_assistant_limiter)]
) -> None:
    enforce_limit(limiter, request, response, "questions")
