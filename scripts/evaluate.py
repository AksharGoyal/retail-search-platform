"""Score keyword, semantic and hybrid search against labelled queries.

Usage:
  uv run python -m scripts.evaluate --dataset wands [--k 10]    # 480 real queries, human labels (WANDS)
  uv run python -m scripts.evaluate --dataset golden [--per-query]  # 15 hand-labelled queries, sample catalog
Needs Elasticsearch with the matching catalog indexed (run the loader first).
"""

import argparse
import csv
import math
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from statistics import mean, quantiles

from app import search, wands
from app.config import ROOT, get_settings
from app.embeddings import load_embedder
from app.wands import JudgedQuery

GOLDEN_PATH = ROOT / "eval" / "golden.csv"
MODES: tuple[search.SearchMode, ...] = ("keyword", "semantic", "hybrid")


def read_golden(path: Path) -> list[JudgedQuery]:
    """Golden CSV: a query and the space-separated IDs of its relevant products (grade 1)."""
    with path.open(newline="", encoding="utf-8") as f:
        return [JudgedQuery(row["query"], dict.fromkeys(row["relevant"].split(), 1)) for row in csv.DictReader(f)]


def relevant_set(grades: Mapping[str, int], min_grade: int) -> frozenset[str]:
    return frozenset(doc for doc, grade in grades.items() if grade >= min_grade)


def precision_at_k(ranked: Sequence[str], relevant: frozenset[str], k: int) -> float:
    """Share of the top k that is relevant. Capped below 1 when a query has fewer than k relevant products."""
    return sum(doc in relevant for doc in ranked[:k]) / k


def recall_at_k(ranked: Sequence[str], relevant: frozenset[str], k: int) -> float:
    """Share of the relevant products found in the top k."""
    if not relevant:
        return 0.0
    return sum(doc in relevant for doc in ranked[:k]) / len(relevant)


def reciprocal_rank(ranked: Sequence[str], relevant: frozenset[str]) -> float:
    """1 / position of the first relevant result; 0 if none. Averaged over queries this is MRR."""
    for position, doc in enumerate(ranked, start=1):
        if doc in relevant:
            return 1 / position
    return 0.0


def ndcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int) -> float:
    """Graded ranking quality, 0 to 1: higher grades near the top score more; 1 is the best possible order.

    Each result adds (2^grade - 1) / log2(position + 1). Divided by the same sum for the ideal order.
    """

    def dcg(gains: Sequence[int]) -> float:
        return sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(gains))

    ideal = dcg(sorted(grades.values(), reverse=True)[:k])
    if ideal == 0:
        return 0.0
    return dcg([grades.get(doc, 0) for doc in ranked[:k]]) / ideal


def main() -> None:
    parser = argparse.ArgumentParser(description="Score search modes against labelled queries.")
    parser.add_argument("--dataset", choices=["wands", "golden"], default="wands")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--per-query", action="store_true", help="also show the top k IDs for every query")
    args = parser.parse_args()

    settings = get_settings()
    es = search.create_client(settings)
    if es is None:
        parser.error("ELASTICSEARCH_URL is not set")
    embedder = load_embedder(settings.embedding_model, settings.embedding_device)
    index, k = settings.search_index, args.k

    if args.dataset == "wands":
        # WANDS grades: 2 Exact, 1 Partial, 0 Irrelevant. Recall, precision and MRR count Exact only.
        queries, min_grade = wands.read_judgments(settings.wands_dir), 2
    else:
        queries, min_grade = read_golden(GOLDEN_PATH), 1

    runners: dict[search.SearchMode, Callable[[str], search.SearchResults]] = {
        "keyword": lambda q: search.search_products(es, index, q, size=k),
        "semantic": lambda q: search.semantic_search(
            es, index, embedder, q, size=k, min_similarity=settings.semantic_min_similarity
        ),
        "hybrid": lambda q: search.hybrid_search(
            es,
            index,
            embedder,
            q,
            size=k,
            min_similarity=settings.semantic_min_similarity,
            candidates=settings.hybrid_candidates,
            rrf_k=settings.rrf_k,
        ),
    }

    ranked: dict[search.SearchMode, list[list[str]]] = {}
    latency_ms: dict[search.SearchMode, list[float]] = {}
    for mode, run in runners.items():
        run(queries[0].query)  # warm-up: first calls pay connection and model start-up costs
        ranked[mode], latency_ms[mode] = [], []
        for q in queries:
            started = time.perf_counter()
            results = run(q.query)
            latency_ms[mode].append((time.perf_counter() - started) * 1000)
            ranked[mode].append([hit.product.id for hit in results.results])
    es.close()

    print(f"{len(queries)} {args.dataset} queries, k={k}, model={settings.embedding_model}\n")
    print(f"| Mode | NDCG@{k} | Precision@{k} | Recall@{k} | MRR | No relevant hit | p50 ms | p95 ms |")
    print("|---|---|---|---|---|---|---|---|")
    for mode in MODES:
        rows = [(r, q.grades, relevant_set(q.grades, min_grade)) for r, q in zip(ranked[mode], queries, strict=True)]
        ndcg = mean(ndcg_at_k(r, g, k) for r, g, _ in rows)
        p = mean(precision_at_k(r, rel, k) for r, _, rel in rows)
        rec = mean(recall_at_k(r, rel, k) for r, _, rel in rows)
        mrr = mean(reciprocal_rank(r, rel) for r, _, rel in rows)
        misses = sum(reciprocal_rank(r, rel) == 0 for r, _, rel in rows)
        cuts = quantiles(latency_ms[mode], n=100)
        print(
            f"| {mode} | {ndcg:.3f} | {p:.3f} | {rec:.3f} | {mrr:.3f} | {misses} of {len(rows)} "
            f"| {cuts[49]:.1f} | {cuts[94]:.1f} |"
        )

    if args.per_query:
        print("\n| Query | " + " | ".join(MODES) + " |")
        print("|---|" + "---|" * len(MODES))
        for i, q in enumerate(queries):
            relevant = relevant_set(q.grades, min_grade)
            # Bold marks a relevant hit.
            cells = [" ".join(f"**{d}**" if d in relevant else d for d in ranked[mode][i]) or "—" for mode in MODES]
            print(f"| {q.query} | " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
