import pytest

from app.dependencies import get_embedder
from app.embeddings import Embedder
from app.main import app
from app.search import VECTOR_FIELD, build_knn
from scripts.evaluate import precision_at_k, recall_at_k, reciprocal_rank


@pytest.fixture
def vectors(search_index, embedder: Embedder | None):
    if embedder is None:
        pytest.skip("semantic search disabled")
    return search_index


def search(client, **params):
    response = client.get("/search", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(body):
    return [hit["product"]["id"] for hit in body["results"]]


# --- Semantic ---


def test_semantic_finds_synonyms(client, vectors):
    # Keyword search returns nothing for these: no shared words.
    assert set(ids(search(client, q="earphones", mode="semantic"))[:2]) == {"P007", "P008"}
    assert ids(search(client, q="trainers", mode="semantic"))[0] == "P001"


def test_semantic_matches_a_described_need(client, vectors):
    assert ids(search(client, q="something to keep me dry in a storm", mode="semantic"))[0] == "P004"


def test_semantic_drops_unrelated_queries(client, vectors):
    # Without a similarity floor, kNN always returns k "nearest" products, even for nonsense.
    body = search(client, q="zzzzqqq", mode="semantic")

    assert body["mode"] == "semantic"
    assert body["results"] == []


def test_semantic_applies_filters(client, vectors):
    assert "P005" in ids(search(client, q="winter coat", mode="semantic"))
    assert "P005" not in ids(search(client, q="winter coat", mode="semantic", in_stock=True))

    body = search(client, q="waterproof", mode="semantic", category="Outdoors")
    assert body["results"]
    assert {hit["product"]["category"] for hit in body["results"]} == {"Outdoors"}


def test_knn_filters_inside_the_search():
    knn = build_knn([0.0, 1.0], category="Footwear", in_stock=True, k=5, min_similarity=0.25)

    assert knn["field"] == VECTOR_FIELD
    assert {"term": {"category": "Footwear"}} in knn["filter"]
    assert knn["num_candidates"] >= knn["k"]


def test_patch_keeps_product_searchable_by_meaning(client, vectors, settings):
    # PATCH rewrites the whole document, so it must re-send the vector too.
    assert client.patch("/products/P008", json={"price": 49.99}).status_code == 200
    vectors.indices.refresh(index=settings.search_index)

    body = search(client, q="earphones", mode="semantic")
    p008 = next(hit["product"] for hit in body["results"] if hit["product"]["id"] == "P008")
    assert p008["price"] == 49.99


# --- Hybrid ---


def test_hybrid_keeps_keyword_wins(client, vectors):
    # Semantic alone finds nothing for a brand name; BM25 finds all four.
    assert search(client, q="Northpeak", mode="semantic")["results"] == []
    assert set(ids(search(client, q="Northpeak", mode="hybrid"))[:4]) == {"P001", "P003", "P004", "P013"}


def test_hybrid_keeps_semantic_wins(client, vectors):
    body = search(client, q="earphones", mode="hybrid")

    assert body["mode"] == "hybrid"
    assert set(ids(body)[:2]) == {"P007", "P008"}


# --- Availability ---


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_semantic_without_model_returns_503(client, search_index, mode):
    app.dependency_overrides[get_embedder] = lambda: None

    response = client.get("/search", params={"q": "earphones", "mode": mode})
    assert response.status_code == 503
    # Keyword search does not need the model.
    assert client.get("/search", params={"q": "boots"}).status_code == 200


def test_unknown_mode_is_rejected(client):
    assert client.get("/search", params={"q": "boots", "mode": "magic"}).status_code == 422


# --- Eval metrics ---


def test_eval_metrics():
    ranked, relevant = ["X", "A", "Y", "B", "Z"], frozenset({"A", "B", "C"})

    assert precision_at_k(ranked, relevant, k=5) == pytest.approx(2 / 5)
    assert recall_at_k(ranked, relevant, k=5) == pytest.approx(2 / 3)
    assert reciprocal_rank(ranked, relevant) == pytest.approx(1 / 2)
    assert reciprocal_rank(["X"], relevant) == 0.0
