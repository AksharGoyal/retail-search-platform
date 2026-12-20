import logging
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal

from elasticsearch import ApiError, Elasticsearch, TransportError, helpers
from pydantic import BaseModel

from app.config import Settings
from app.embeddings import Embedder, product_text
from app.models import Product

logger = logging.getLogger(__name__)

# Errors meaning "Elasticsearch is unreachable or rejected the request".
SearchError = (ApiError, TransportError)

SearchMode = Literal["keyword", "semantic", "hybrid"]

VECTOR_FIELD = "embedding"

# Searchable text uses the built-in English analyzer: lowercase, stop words, stemming ("hikes" → "hike").
# keyword fields are exact values for filtering; each also gets a .text sub-field for full-text matching.
INDEX_SETTINGS: dict[str, Any] = {"number_of_shards": 1, "number_of_replicas": 0}
INDEX_MAPPINGS: dict[str, Any] = {
    "dynamic": "strict",
    "properties": {
        "id": {"type": "keyword"},
        "name": {"type": "text", "analyzer": "english"},
        "description": {"type": "text", "analyzer": "english"},
        "category": {"type": "keyword", "fields": {"text": {"type": "text", "analyzer": "english"}}},
        "brand": {"type": "keyword", "fields": {"text": {"type": "text", "analyzer": "english"}}},
        "price": {"type": "scaled_float", "scaling_factor": 100},
        "stock": {"type": "integer"},
    },
}

# A name match counts 3×, category and brand 2×, description 1×.
SEARCH_FIELDS = ["name^3", "category.text^2", "brand.text^2", "description"]


class SearchHit(BaseModel):
    score: float
    product: Product


class SearchResults(BaseModel):
    query: str
    mode: SearchMode
    total: int
    results: list[SearchHit]


def vector_mapping(dims: int) -> dict[str, Any]:
    # Plain HNSW keeps full float vectors; ES would otherwise quantize them, trading accuracy for memory.
    return {
        "type": "dense_vector",
        "dims": dims,
        "similarity": "cosine",
        "index_options": {"type": "hnsw"},
    }


def create_client(settings: Settings) -> Elasticsearch | None:
    if settings.elasticsearch_url is None:
        return None
    return Elasticsearch(
        str(settings.elasticsearch_url),
        request_timeout=settings.elasticsearch_timeout_seconds,
    )


def ensure_index(client: Elasticsearch, index: str, vector_dims: int | None = None) -> None:
    vector = {VECTOR_FIELD: vector_mapping(vector_dims)} if vector_dims else {}
    if not client.indices.exists(index=index):
        mappings = {**INDEX_MAPPINGS, "properties": {**INDEX_MAPPINGS["properties"], **vector}}
        client.indices.create(index=index, settings=INDEX_SETTINGS, mappings=mappings)
    elif vector:
        # Adding a field to an existing index is allowed; changing its dims is not and fails loudly.
        client.indices.put_mapping(index=index, properties=vector)


def to_document(product: Product, vector: list[float] | None) -> dict[str, Any]:
    doc = product.model_dump()
    if vector is not None:
        doc[VECTOR_FIELD] = vector
    return doc


def index_products(
    client: Elasticsearch,
    index: str,
    products: Sequence[Product],
    embedder: Embedder | None = None,
    refresh: bool = False,
    batch_size: int = 500,
    progress: Callable[[int], None] | None = None,
) -> int:
    """Bulk upsert, using the product ID as the document ID so re-indexing never duplicates."""
    count = 0
    # Batches keep memory flat: 43k vectors as Python lists would take ~400 MB at once.
    for start in range(0, len(products), batch_size):
        batch = products[start : start + batch_size]
        # One model call per batch is much faster than embedding products one by one.
        vectors: Sequence[list[float] | None] = (
            embedder.embed([product_text(p) for p in batch]) if embedder else [None] * len(batch)
        )
        actions = (
            {"_op_type": "index", "_index": index, "_id": p.id, "_source": to_document(p, v)}
            for p, v in zip(batch, vectors, strict=True)
        )
        indexed, _ = helpers.bulk(client, actions)
        count += indexed
        if progress is not None:
            progress(count)
    # refresh makes documents searchable now instead of within ~1 s; done once, not per batch.
    if refresh:
        client.indices.refresh(index=index)
    return count


def count_documents(client: Elasticsearch, index: str) -> int:
    if not client.indices.exists(index=index):
        return 0
    return int(client.count(index=index)["count"])


def delete_missing(client: Elasticsearch, index: str, keep_ids: set[str]) -> int:
    """Remove documents whose product is no longer in the catalog."""
    stale = [
        hit["_id"]
        for hit in helpers.scan(client, index=index, query={"query": {"match_all": {}}}, _source=False)
        if hit["_id"] not in keep_ids
    ]
    if stale:
        helpers.bulk(client, ({"_op_type": "delete", "_index": index, "_id": i} for i in stale))
    return len(stale)


def index_product(client: Elasticsearch, index: str, product: Product, embedder: Embedder | None = None) -> None:
    vector = embedder.embed_one(product_text(product)) if embedder else None
    client.index(index=index, id=product.id, document=to_document(product, vector))


def build_filters(category: str | None, in_stock: bool) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    if category is not None:
        filters.append({"term": {"category": category}})
    if in_stock:
        filters.append({"range": {"stock": {"gt": 0}}})
    return filters


def build_query(query: str, category: str | None, in_stock: bool) -> dict[str, Any]:
    return {
        "bool": {
            # must: affects the BM25 score. filter: yes/no only, no scoring, cacheable.
            "must": {
                "multi_match": {
                    "query": query,
                    "fields": SEARCH_FIELDS,
                    "type": "best_fields",
                    "tie_breaker": 0.3,
                }
            },
            "filter": build_filters(category, in_stock),
        }
    }


def build_knn(
    vector: list[float], category: str | None, in_stock: bool, k: int, min_similarity: float
) -> dict[str, Any]:
    return {
        "field": VECTOR_FIELD,
        "query_vector": vector,
        "k": k,
        # How many neighbours HNSW examines per shard: more is slower but more accurate.
        "num_candidates": max(100, k * 2),
        # Filtering inside kNN finds k matching products; filtering afterwards could leave fewer than k.
        "filter": build_filters(category, in_stock),
        "similarity": min_similarity,
    }


def to_results(query: str, mode: SearchMode, response: Any) -> SearchResults:
    hits = response["hits"]
    return SearchResults(
        query=query,
        mode=mode,
        total=hits["total"]["value"],
        results=[
            SearchHit(score=hit["_score"], product=Product.model_validate(hit["_source"]))
            for hit in hits["hits"]
        ],
    )


def search_products(
    client: Elasticsearch,
    index: str,
    query: str,
    category: str | None = None,
    in_stock: bool = False,
    size: int = 10,
) -> SearchResults:
    response = client.search(
        index=index,
        query=build_query(query, category, in_stock),
        size=size,
        track_total_hits=True,
        source_excludes=[VECTOR_FIELD],
    )
    return to_results(query, "keyword", response)


def semantic_search(
    client: Elasticsearch,
    index: str,
    embedder: Embedder,
    query: str,
    category: str | None = None,
    in_stock: bool = False,
    size: int = 10,
    min_similarity: float = 0.0,
) -> SearchResults:
    knn = build_knn(embedder.embed_one(query), category, in_stock, size, min_similarity)
    response = client.search(index=index, knn=knn, size=size, source_excludes=[VECTOR_FIELD])
    return to_results(query, "semantic", response)


def has_name_match(client: Elasticsearch, index: str, query: str) -> bool:
    """True if some product name contains every word of the query (after stemming and stop words).

    Catches brand and model names ("delta trinsic") that a sentence model barely understands.
    """
    response = client.search(
        index=index,
        query={"match": {"name": {"query": query, "operator": "and"}}},
        size=0,
        terminate_after=1,
    )
    return response["hits"]["total"]["value"] > 0


def rrf(rankings: Iterable[Sequence[str]], k: int) -> list[tuple[str, float]]:
    """Reciprocal rank fusion: sum 1/(k + rank) per ID. Uses ranks only, so BM25 and cosine scales never mix."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


def hybrid_search(
    client: Elasticsearch,
    index: str,
    embedder: Embedder,
    query: str,
    category: str | None = None,
    in_stock: bool = False,
    size: int = 10,
    min_similarity: float = 0.0,
    candidates: int = 50,
    rrf_k: int = 60,
) -> SearchResults:
    keyword = search_products(client, index, query, category, in_stock, candidates)
    semantic = semantic_search(client, index, embedder, query, category, in_stock, candidates, min_similarity)

    products = {hit.product.id: hit.product for hit in [*keyword.results, *semantic.results]}
    fused = rrf(
        [[hit.product.id for hit in keyword.results], [hit.product.id for hit in semantic.results]],
        rrf_k,
    )
    return SearchResults(
        query=query,
        mode="hybrid",
        total=len(fused),
        results=[SearchHit(score=score, product=products[doc_id]) for doc_id, score in fused[:size]],
    )
