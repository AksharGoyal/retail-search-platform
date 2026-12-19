import logging
from collections.abc import Iterable
from typing import Any

from elasticsearch import ApiError, Elasticsearch, TransportError, helpers
from pydantic import BaseModel

from app.config import Settings
from app.models import Product

logger = logging.getLogger(__name__)

# Errors meaning "Elasticsearch is unreachable or rejected the request".
SearchError = (ApiError, TransportError)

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
    total: int
    results: list[SearchHit]


def create_client(settings: Settings) -> Elasticsearch | None:
    if settings.elasticsearch_url is None:
        return None
    return Elasticsearch(
        str(settings.elasticsearch_url),
        request_timeout=settings.elasticsearch_timeout_seconds,
    )


def ensure_index(client: Elasticsearch, index: str) -> None:
    if not client.indices.exists(index=index):
        client.indices.create(index=index, settings=INDEX_SETTINGS, mappings=INDEX_MAPPINGS)


def index_products(client: Elasticsearch, index: str, products: Iterable[Product], refresh: bool = False) -> int:
    """Bulk upsert, using the product ID as the document ID so re-indexing never duplicates."""
    actions = (
        {"_op_type": "index", "_index": index, "_id": p.id, "_source": p.model_dump()}
        for p in products
    )
    # refresh=True makes documents searchable immediately; fine for small batches, costly for huge ones.
    count, _ = helpers.bulk(client, actions, refresh=refresh)
    return count


def index_product(client: Elasticsearch, index: str, product: Product) -> None:
    client.index(index=index, id=product.id, document=product.model_dump())


def build_query(query: str, category: str | None, in_stock: bool) -> dict[str, Any]:
    filters: list[dict[str, Any]] = []
    if category is not None:
        filters.append({"term": {"category": category}})
    if in_stock:
        filters.append({"range": {"stock": {"gt": 0}}})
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
            "filter": filters,
        }
    }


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
    )
    hits = response["hits"]
    return SearchResults(
        query=query,
        total=hits["total"]["value"],
        results=[
            SearchHit(score=hit["_score"], product=Product.model_validate(hit["_source"]))
            for hit in hits["hits"]
        ],
    )
