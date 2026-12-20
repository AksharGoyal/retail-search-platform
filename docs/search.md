# Search: how it works and how well

One endpoint, three modes: `GET /search?q=...&mode=keyword|semantic|hybrid`.

## The three modes

**Keyword (BM25).** Elasticsearch's default ranking. A product scores higher when the query's words:
- appear more often in it (with diminishing returns),
- are rare across the catalog ("waterproof" counts more than "for"),
- appear in a shorter field (a match in a 4-word name beats one in a long description).

Name matches count 3×, category and brand 2×, description 1×. The English analyzer lowercases, drops stop words and stems ("hikes" matches "hiking").

**Semantic (vectors).** A local model ([all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2)) turns each product's name, category and description into 384 numbers. Similar meanings point in similar directions. The query is embedded the same way, and Elasticsearch returns the products with the highest cosine similarity (HNSW index). Results below similarity 0.25 are dropped, so nonsense queries return nothing.

**Hybrid.** Runs both and merges them with reciprocal rank fusion: each product scores `1/(60 + rank)` in each list, summed. A product high in both lists wins; one found by only one method still appears.

**Filters** (`category`, `in_stock`) narrow results without changing scores. `category` is an exact match (`Massage Chairs`, not `massage chairs`).

## Results on real queries (WANDS)

480 real customer queries, 42,994 products, scored with WANDS's human labels (Exact = 2, Partial = 1, Irrelevant = 0).

```bash
uv run python -m scripts.evaluate --dataset wands --k 10
```

| Mode | NDCG@10 | Precision@10 | Recall@10 | MRR | p50 | p95 |
|---|---|---|---|---|---|---|
| keyword | 0.698 | 0.345 | 0.212 | 0.532 | 4.0 ms | 8.6 ms |
| semantic | 0.658 | 0.336 | 0.199 | 0.512 | 11.6 ms | 19.6 ms |
| hybrid | **0.724** | **0.366** | **0.215** | **0.545** | 16.5 ms | 21.0 ms |

Latency is measured in-process (Elasticsearch in Docker, query embedding on CPU), from a single run on a quiet MacBook. Latency on a busy machine can be several times higher.

**What it means:**
- **Hybrid is best on every quality metric**: +3.7% NDCG over keyword, for about 4× the latency.
- **Keyword beats semantic on real queries.** Real shoppers mostly type product words ("salon chair", "turquoise pillows"), which BM25 handles well. The hand-written set below said the opposite, which is why evaluating on real queries matters.
- **Recall@10 is low by design.** The median query has 10 Exact products, some have hundreds; 10 results can't cover them. NDCG and MRR are the useful numbers.
- **101 of 480 queries have no Exact-labelled product**, so they score 0 on MRR in every mode.
- **Unlabelled products count as irrelevant.** WANDS labels a median of 215 products per query. A relevant product nobody labelled lowers the score, which may slightly understate semantic search.

**Metrics in one line each:**
- **NDCG@10:** how close the top 10 is to the best possible order, using all three grades (1 = perfect).
- **Precision@10:** share of the top 10 that is relevant.
- **Recall@10:** share of all relevant products that made the top 10.
- **MRR:** 1 / position of the first relevant result, averaged (1 = always first).

**Next steps the eval makes measurable:** tune field boosts and the 0.25 similarity cut-off on WANDS (with a held-out split to avoid overfitting), try a larger embedding model, index more product features (material, dimensions).

## Results on the sample catalog (15 hand-written queries)

The first eval, before WANDS: 15 products, 15 queries in [`eval/golden.csv`](../eval/golden.csv), written before looking at results.

```bash
CATALOG_SOURCE=sample uv run python -m app.loader --force
uv run python -m scripts.evaluate --dataset golden --k 5 --per-query
```

| Mode | Precision@5 | Recall@5 | MRR | Queries with no hit |
|---|---|---|---|---|
| keyword | 0.19 | 0.73 | 0.63 | 4 of 15 |
| semantic | 0.19 | 0.79 | **0.83** | 2 of 15 |
| hybrid | **0.24** | **0.86** | **0.83** | **1 of 15** |

Where each mode wins:

| Query | keyword | semantic | hybrid |
|---|---|---|---|
| `earphones` | nothing (no shared word) | both headphones, top 2 | both, top 2 |
| `trainers` | nothing | running shoes first | running shoes first |
| `something to keep me dry in a storm` | rain jacket 2nd | rain jacket 1st | rain jacket 1st |
| `Northpeak` (a brand) | all 4 products | nothing | all 4 products |
| `parka` | nothing | nothing | nothing |

- **Semantic wins on synonyms and described needs. Keyword wins on brand names and exact terms**, which a sentence model barely understands. Hybrid keeps both kinds of win.
- **"parka" fails everywhere**: there's no shared word, and the model doesn't place "parka" near "down winter coat". Fixes to test: synonyms at index time, a larger model.
- **Limits:** with 15 queries, one query moves recall by ~0.07, and the labels were written by one person. That's why the project moved to WANDS.

Latency on the sample catalog (1,000 requests, Docker): p50 keyword 2.9 ms, semantic 9.4 ms, hybrid 9.9 ms. Nearly all the extra time is embedding the query (~7 ms in Docker, ~4 ms natively on the Mac).
