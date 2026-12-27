import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from app import assistant, repository, search
from app.assistant import AssistantAnswer, AssistantQuestion
from app.dependencies import AppSettings, EmbedderDep, LLMDep, Pool, SearchClient, limit_assistant
from app.llm import LLMBusyError, LLMError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["assistant"])

# Roughly one answer from the local model on CPU.
BUSY_RETRY_SECONDS = 45

ASSISTANT_ERRORS: dict[int | str, dict[str, Any]] = {
    429: {"description": "Too many questions from this client; retry after Retry-After seconds"},
    503: {"description": "Search or the language model is not configured, unavailable or busy"},
}


@router.post("/assistant", responses=ASSISTANT_ERRORS, dependencies=[Depends(limit_assistant)])
def ask_assistant(
    body: AssistantQuestion,
    es: SearchClient,
    embedder: EmbedderDep,
    llm: LLMDep,
    pool: Pool,
    settings: AppSettings,
) -> AssistantAnswer:
    if not (question := body.question.strip()):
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
    except LLMBusyError:
        raise HTTPException(
            status_code=503,
            detail="Assistant is busy, try again shortly",
            headers={"Retry-After": str(BUSY_RETRY_SECONDS)},
        ) from None
    except LLMError:
        logger.exception("assistant model call failed for %r", question)
        raise HTTPException(status_code=503, detail="Assistant is temporarily unavailable") from None
