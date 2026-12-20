import pytest

from app.search import rrf


def ids(fused: list[tuple[str, float]]) -> list[str]:
    return [doc_id for doc_id, _ in fused]


def test_rewards_agreement():
    fused = rrf([["A", "B", "C"], ["B", "D"]], k=60)

    assert ids(fused)[0] == "B"
    assert set(ids(fused)) == {"A", "B", "C", "D"}
    assert fused[0][1] == pytest.approx(1 / 62 + 1 / 61)


def test_keyword_miss_still_ranks_semantic_hits():
    # "earphones": BM25 finds nothing relevant, vectors find both products.
    keyword = ["P011"]
    semantic = ["P008", "P007", "P011"]

    fused = rrf([keyword, semantic], k=60)

    # P011 is in both lists, so it wins; the semantic-only hits keep their order.
    assert ids(fused) == ["P011", "P008", "P007"]


def test_single_ranking_keeps_its_order():
    assert ids(rrf([["C", "A", "B"]], k=60)) == ["C", "A", "B"]


def test_scores_use_rank_not_raw_score():
    # Same order, any underlying scores: result depends on position only.
    fused = rrf([["A", "B"], ["A", "B"]], k=60)

    assert fused == [("A", pytest.approx(2 / 61)), ("B", pytest.approx(2 / 62))]


def test_k_trades_top_rank_against_agreement():
    # A is first in one list; B is third in both.
    rankings = [["A", "X", "B"], ["Y", "Z", "B"]]

    # Small k: a single first place beats agreement lower down.
    assert ids(rrf(rankings, k=0))[0] == "A"
    # Large k flattens rank differences, so agreement wins.
    assert ids(rrf(rankings, k=60))[0] == "B"


def test_ties_keep_first_seen_order():
    # Equal scores must sort the same way every call, or pages would shuffle.
    assert ids(rrf([["A"], ["B"]], k=60)) == ["A", "B"]
    assert ids(rrf([["B"], ["A"]], k=60)) == ["B", "A"]


def test_empty_input():
    assert rrf([], k=60) == []
    assert rrf([[], []], k=60) == []
