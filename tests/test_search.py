import pytest
from elasticsearch import Elasticsearch

from app.dependencies import get_search
from app.main import app
from app.search import SEARCH_FIELDS, build_query


def search(client, **params):
    response = client.get("/search", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(body):
    return [hit["product"]["id"] for hit in body["results"]]


# --- Ranking ---


def test_best_match_ranks_first(client, search_index):
    body = search(client, q="waterproof boots")

    assert ids(body)[0] == "P003"
    assert body["query"] == "waterproof boots"


def test_results_are_sorted_by_score(client, search_index):
    scores = [hit["score"] for hit in search(client, q="waterproof")["results"]]

    assert len(scores) >= 2
    assert scores == sorted(scores, reverse=True)


def test_stemming_matches_word_forms(client, search_index):
    # "hike" matches "Hiking" in the name and "hikes" in the description.
    assert "P003" in ids(search(client, q="hike"))


def test_name_is_boosted_above_description():
    query = build_query("anything", category=None, in_stock=False)

    assert query["bool"]["must"]["multi_match"]["fields"] == SEARCH_FIELDS
    assert "name^3" in SEARCH_FIELDS and "description" in SEARCH_FIELDS


def test_no_matches_returns_empty_results(client, search_index):
    body = search(client, q="zzzzqqq")

    assert body["total"] == 0
    assert body["results"] == []


# --- Filters ---


def test_category_filter(client, search_index):
    unfiltered = search(client, q="waterproof")
    filtered = search(client, q="waterproof", category="Outdoors")

    assert {"P003", "P013"} <= set(ids(unfiltered))
    assert ids(filtered) == ["P013"]


def test_category_filter_is_exact(client, search_index):
    # keyword field: exact value, case-sensitive.
    assert search(client, q="waterproof", category="outdoors")["total"] == 0


def test_in_stock_filter_hides_sold_out(client, search_index):
    assert "P005" in ids(search(client, q="coat"))
    assert "P005" not in ids(search(client, q="coat", in_stock=True))


def test_size_limits_results_but_not_total(client, search_index):
    body = search(client, q="waterproof", size=1)

    assert len(body["results"]) == 1
    assert body["total"] > 1


# --- Index stays in sync with Postgres ---


def test_patch_updates_search_results(client, search_index, settings):
    client.patch("/products/P003", json={"price": 150.0})
    search_index.indices.refresh(index=settings.search_index)

    hit = search(client, q="waterproof boots")["results"][0]
    assert hit["product"]["id"] == "P003"
    assert hit["product"]["price"] == 150.0


# --- Validation and failure handling ---


@pytest.mark.parametrize(
    "params",
    [{}, {"q": ""}, {"q": "   "}, {"q": "boots", "size": 0}, {"q": "boots", "size": 51}],
)
def test_invalid_requests_are_rejected(client, params):
    assert client.get("/search", params=params).status_code == 422


def test_search_not_configured_returns_503(client):
    app.dependency_overrides[get_search] = lambda: None

    assert client.get("/search", params={"q": "boots"}).status_code == 503


def test_search_unavailable_returns_503(client):
    unreachable = Elasticsearch("http://localhost:1", request_timeout=0.2, max_retries=0)
    app.dependency_overrides[get_search] = lambda: unreachable

    response = client.get("/search", params={"q": "boots"})

    assert response.status_code == 503
    assert response.json() == {"detail": "Search is temporarily unavailable"}


# --- Known limitation, kept as a test so it's visible ---


@pytest.mark.parametrize("query", ["earphones", "parka", "trainers"])
def test_known_gap_vocabulary_mismatch(client, search_index, query):
    """BM25 only matches words. Relevant products exist (earbuds, a down coat, running shoes)
    but share no words with these queries, so keyword search finds nothing."""
    assert search(client, q=query)["total"] == 0


def test_known_gap_partial_mismatch(client, search_index):
    """The rain jacket is waterproof, but its description says "keeps rain out", so it's missed."""
    assert "P004" not in ids(search(client, q="waterproof"))
