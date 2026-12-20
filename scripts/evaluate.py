"""Score keyword, semantic and hybrid search against hand-labelled golden queries.

Usage: uv run python -m scripts.evaluate [--k 5] [--per-query]
Needs Elasticsearch with the catalog indexed (run the loader first).
"""

import argparse
import csv
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

from app import search
from app.config import ROOT, get_settings
from app.embeddings import load_embedder

GOLDEN_PATH = ROOT / "eval" / "golden.csv"
MODES: tuple[search.SearchMode, ...] = ("keyword", "semantic", "hybrid")


@dataclass(frozen=True)
class GoldenQuery:
    query: str
    relevant: frozenset[str]


def read_golden(path: Path) -> list[GoldenQuery]:
    with path.open(newline="", encoding="utf-8") as f:
        return [GoldenQuery(row["query"], frozenset(row["relevant"].split())) for row in csv.DictReader(f)]


def precision_at_k(ranked: Sequence[str], relevant: frozenset[str], k: int) -> float:
    """Share of the top k that is relevant. Capped below 1 when a query has fewer than k relevant products."""
    return sum(doc in relevant for doc in ranked[:k]) / k


def recall_at_k(ranked: Sequence[str], relevant: frozenset[str], k: int) -> float:
    """Share of the relevant products found in the top k."""
    return sum(doc in relevant for doc in ranked[:k]) / len(relevant)


def reciprocal_rank(ranked: Sequence[str], relevant: frozenset[str]) -> float:
    """1 / position of the first relevant result; 0 if none. Averaged over queries this is MRR."""
    for position, doc in enumerate(ranked, start=1):
        if doc in relevant:
            return 1 / position
    return 0.0


def main() -> None:
    parser = argparse.ArgumentParser(description="Score search modes against golden queries.")
    parser.add_argument("--golden", type=Path, default=GOLDEN_PATH)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--per-query", action="store_true", help="also show the top k IDs for every query")
    args = parser.parse_args()

    settings = get_settings()
    es = search.create_client(settings)
    if es is None:
        parser.error("ELASTICSEARCH_URL is not set")
    embedder = load_embedder(settings.embedding_model, settings.embedding_device)
    index, k = settings.search_index, args.k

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

    golden = read_golden(args.golden)
    ranked = {
        mode: [[hit.product.id for hit in run(g.query).results] for g in golden] for mode, run in runners.items()
    }
    es.close()

    print(f"{len(golden)} golden queries, k={k}, model={settings.embedding_model}\n")
    print(f"| Mode | Precision@{k} | Recall@{k} | MRR | Queries with no relevant hit |")
    print("|---|---|---|---|---|")
    for mode in MODES:
        rows = list(zip(ranked[mode], golden, strict=True))
        p = mean(precision_at_k(r, g.relevant, k) for r, g in rows)
        rec = mean(recall_at_k(r, g.relevant, k) for r, g in rows)
        mrr = mean(reciprocal_rank(r, g.relevant) for r, g in rows)
        misses = sum(reciprocal_rank(r, g.relevant) == 0 for r, g in rows)
        print(f"| {mode} | {p:.2f} | {rec:.2f} | {mrr:.2f} | {misses} |")

    if args.per_query:
        print("\n| Query | Relevant | " + " | ".join(MODES) + " |")
        print("|---|---|" + "---|" * len(MODES))
        for i, g in enumerate(golden):
            # Bold marks a relevant hit.
            cells = [
                " ".join(f"**{d}**" if d in g.relevant else d for d in ranked[mode][i]) or "—" for mode in MODES
            ]
            print(f"| {g.query} | {' '.join(sorted(g.relevant))} | " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
