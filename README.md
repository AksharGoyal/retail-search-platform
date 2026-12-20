# Retail Search Platform

[![CI](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml)

A product search backend for an online store, built step by step: a REST API over a product catalog, then a database, caching, keyword and vector search, and an AI shopping assistant.

The catalog is **[WANDS](https://github.com/wayfair/WANDS)**, Wayfair's public product search dataset (MIT license): 42,994 real furniture and home products, plus 480 real customer queries with 233,448 human relevance labels used for evaluation. WANDS has no prices, stock or brands, so price and stock are **synthetic** (generated from a fixed seed) and brand is empty. Tests and CI use a 15-product synthetic sample catalog instead.

## Architecture

```
WANDS (fetched once, SHA-256 checked) ──► convert ──► catalog CSV
                                                        │
                              loader (validate, skip if unchanged, sync) ──► Postgres  (source of truth)
                              ├─ invalidate ──► Redis
                              └─ embed + bulk index ──► Elasticsearch  (text + 384-d vectors)

client ──► FastAPI ── GET /products/{id} ──► Redis, on miss Postgres   (cache-aside)
                  ├── PATCH /products/{id} ─► Postgres, delete Redis key, re-index document
                  └── GET /search?q=&mode= ─► Elasticsearch: BM25, kNN on vectors, or both fused (RRF)
```

## Run it

### With Docker (recommended)

```bash
docker compose up --build
```

To allow `PATCH`, set a key first: `export ADMIN_API_KEY=$(openssl rand -hex 32)`. Without it the API is read-only.

This starts Postgres, Redis and Elasticsearch, runs the loader to load and index the catalog, then starts the API after the load succeeds. The first run fetches WANDS (~96 MB, kept in a Docker volume) and embeds all 43k products, which takes a while on CPU (see [Loading data](#loading-data)). Later runs see the same catalog is already loaded and skip straight to the API. `CATALOG_SOURCE=sample docker compose up --build` uses the 15-product sample instead. Elasticsearch needs about 1 GB of memory available to Docker. The image includes the embedding model, so containers never download it at runtime.

Open http://localhost:8000/docs for interactive API docs.

### Locally

Requires [uv](https://docs.astral.sh/uv/) and Docker for Postgres.

```bash
uv sync
echo 'DATABASE_URL=postgresql://retail:retail@localhost:5432/retail' > .env
echo 'REDIS_URL=redis://localhost:6379/0' >> .env
echo 'ELASTICSEARCH_URL=http://localhost:9200' >> .env
docker compose up -d db redis elasticsearch
CATALOG_SOURCE=wands uv run python -m app.loader   # or leave it out for the 15-product sample
uv run uvicorn app.main:app --reload
```

## Configuration

Settings are read from environment variables, or from a local `.env` file, which is git-ignored. They're validated at startup, so a missing or malformed value fails immediately with a clear error.

| Variable | Default | Purpose |
|----------|---------|---------|
| `DATABASE_URL` | **required** | Postgres connection string |
| `DB_POOL_MIN_SIZE` | `1` | Connections kept open |
| `DB_POOL_MAX_SIZE` | `5` | Upper limit on connections |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | How long to wait for a connection |
| `CATALOG_SOURCE` | `sample` (`wands` in Compose) | `wands`: 43k real products, fetched on first load. `sample`: the 15-product test catalog |
| `CATALOG_CSV` | `data/products.csv` | The sample catalog file |
| `WANDS_DIR` | `data/wands` | Where fetched WANDS files and the converted catalog are kept (git-ignored) |
| `REDIS_URL` | unset | Redis for caching. Unset disables the cache |
| `CACHE_TTL_SECONDS` | `300` | How long a cached product lives |
| `REDIS_TIMEOUT_SECONDS` | `0.2` | Give up on Redis and fall back to Postgres after this |
| `ELASTICSEARCH_URL` | unset | Elasticsearch for `/search`. Unset disables search (503) and indexing |
| `SEARCH_INDEX` | `products` | Index name |
| `ELASTICSEARCH_TIMEOUT_SECONDS` | `2` | Request timeout for Elasticsearch |
| `SEMANTIC_SEARCH_ENABLED` | `true` | Load the embedding model and index vectors. `false` makes semantic and hybrid return 503 |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Local embedding model, downloaded on first use |
| `EMBEDDING_DEVICE` | `cpu` | Where the model runs |
| `SEMANTIC_MIN_SIMILARITY` | `0.25` | Cosine similarity below this is treated as unrelated |
| `HYBRID_CANDIDATES` | `50` | Results taken from each ranker before fusing |
| `ADMIN_API_KEY` | unset | Required in the `X-API-Key` header for `PATCH`. Unset or empty: every write is refused |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | `60` | Searches per client IP per minute, counted in Redis. `0` (or no Redis) disables the limit |
| `RRF_K` | `60` | Rank fusion constant: higher flattens the gap between top ranks |

Docker Compose builds `DATABASE_URL` from `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`, with local defaults of `retail`. `POSTGRES_PORT` and `API_PORT` change the host ports if 5432 or 8000 are taken.

## Loading data

```bash
docker compose run --rm loader            # reload if the catalog changed
docker compose run --rm loader --force    # reload even if it didn't
```

Locally: `uv run python -m app.loader [--csv path/to/file.csv] [--force]`.

With `CATALOG_SOURCE=wands`, [`app/wands.py`](app/wands.py) first:
1. Fetches `product.csv`, `query.csv` and `label.csv` from a **pinned WANDS commit**, unless a cached copy with the right SHA-256 hash exists. A download is checked before it replaces anything, so a corrupt or changed file fails loudly.
2. Converts products to this app's schema: ID `W<product_id>`, the first product class as category (else the last level of the category path), the description plus color and style features, generated price and stock, empty brand. Prices follow a log-normal spread (median about $150); about 10% of products are out of stock.

Then the loader:
1. **Skips the load** if the same file (by SHA-256), embedded with the same model into the same index, was the last completed load **and** Postgres and Elasticsearch both still hold that many products. A wiped volume, truncated table or deleted index triggers a full reload.
2. Validates every row with the `Product` model and reports **all** bad rows at once, with line numbers, and rejects duplicate IDs.
3. Syncs Postgres in **one transaction**: upserts every row and deletes products that are no longer in the file. The file is a full snapshot: either the whole catalog changes or nothing does.
4. Deletes the cached copies of every loaded or removed product.
5. Embeds and bulk-indexes products into Elasticsearch in batches of 500, then removes documents for deleted products.
6. Records the load only after everything succeeded, so a load that fails halfway is retried in full next time.

**Measured on a MacBook (native, not Docker):**

| Step | Time |
|---|---|
| Fetch WANDS (~96 MB) | once per machine or Docker volume |
| Convert + validate 42,994 rows | ~6 s |
| Full load: Postgres sync + embed + index 42,994 products, model on Apple GPU (`EMBEDDING_DEVICE=mps`) | 222 s |
| Embedding throughput, CPU vs Apple GPU | 141 vs 448 products/s (so ~5 min on CPU) |
| Re-run with the same catalog (skipped) | 2 s, mostly hashing the 21 MB file |

Docker runs the model on CPU (containers can't use the Mac GPU), so a first load in Compose takes several minutes. A second `docker compose up` fetched WANDS into its own volume, produced a byte-identical catalog, and skipped the load.

## Tests

```bash
docker compose up -d db redis elasticsearch
uv run pytest
```

108 tests, most against real Postgres 18, Redis 8 and Elasticsearch 9, with the real embedding model, on the 15-product sample catalog. Tests use their own database (`retail_test`), index (`products_test`) and Redis DB (15), so running them never wipes the dev catalog:
- **API:** pagination (pages, walking the whole catalog via `next_after`, last page, invalid limits), lookup, 404, out-of-stock items, and changes in the database showing up through the API.
- **Loader:** bad prices, negative stock, empty names, wrong types, unknown columns, duplicate IDs, all errors reported together, loading twice is idempotent, upserts update existing rows, products missing from the file are deleted, an unchanged catalog is skipped only while both stores still hold it.
- **Auth:** `PATCH` without a key, with a wrong key (nothing changes), or with no key configured (unset or empty) gets `401`; reads need no key.
- **Rate limiting:** IPv4 and IPv6 /64 client keys, forwarded headers ignored, the limit-th request allowed and the next blocked with `Retry-After`, separate counts per client, a new window resets, counters expire, Redis down fails open, `429` from `/search` while product reads still work.
- **WANDS:** conversion to the app schema, category fallback, de-duplicated features, deterministic synthetic values, cached files reused, a download with the wrong hash rejected, labels graded, NDCG.
- **Database:** the `CHECK` constraint rejects a negative price, even when inserted directly.
- **Caching:** miss then hit, TTL set, a direct database write stays hidden until invalidation, `PATCH` deletes the key, 404s aren't cached, Redis down still serves from Postgres, cache disabled.
- **Updates:** partial `PATCH`, 404 for unknown IDs, and 422 for empty bodies, invalid values or fields that can't be changed.
- **Search:** best match first, scores in descending order, stemming, category and in-stock filters, exact-match category, `size` vs `total`, `PATCH` changes showing up in search, 422 for empty or oversized requests, 503 when Elasticsearch is down or not configured.
- **Known gap, kept as a test:** in keyword mode, queries that share no words with relevant products ("earphones", "parka", "trainers") return nothing.
- **Semantic and hybrid:** synonyms and described needs find the right product, nonsense returns nothing, filters apply inside kNN, `PATCH` keeps the vector, hybrid keeps both brand-name and synonym wins, 503 without the model while keyword search keeps working, rank fusion and eval metrics unit-tested.
- **Configuration:** `DATABASE_URL` is required, non-Postgres URLs and invalid pool sizes are rejected.

CI type-checks with pyright, runs the tests against Postgres, Redis and Elasticsearch service containers, then starts the full compose stack and smoke-tests the API, including a cache hit, a keyword search and a semantic search.

## API

| Method | Path | Returns |
|--------|------|---------|
| GET | `/products?limit=&after=` | One page of products ordered by ID as text, so `W10` comes before `W2` (`limit` 1–200, default 50). `next_after` is the ID to pass as `after` for the next page, `null` on the last |
| GET | `/products/{id}` | One product, or `404`. Header `X-Cache: HIT`, `MISS` or `BYPASS` |
| PATCH | `/products/{id}` | Update `price` and/or `stock`. Needs header `X-API-Key: $ADMIN_API_KEY`, else `401`. Returns the updated product |
| GET | `/search?q=` | Products ranked by relevance. Optional `mode` (`keyword` default, `semantic`, `hybrid`), `category`, `in_stock=true`, `size` (1–50, default 10). Rate-limited per client IP: `X-RateLimit-Limit`/`X-RateLimit-Remaining` headers, `429` with `Retry-After` when exceeded |

```bash
curl 'localhost:8000/products?limit=3'
curl 'localhost:8000/products?limit=3&after=W10'
curl -i localhost:8000/products/W7465
curl -X PATCH localhost:8000/products/W7465 -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' -d '{"price": 99.0}'
curl 'localhost:8000/search?q=salon+chair&in_stock=true'
curl 'localhost:8000/search?q=turquoise+pillows&mode=hybrid'
```

## Search

Three modes on one endpoint, all in Elasticsearch: `keyword` (BM25), `semantic` (vectors) and `hybrid` (both).

### Keyword (BM25)

Keyword search, ranked by **BM25**, Elasticsearch's default scoring. A product scores higher when the query's words:
- appear more often in it, with diminishing returns,
- are rare across the catalog, so "waterproof" counts for more than "for",
- appear in a shorter field, so a match in a 4-word name beats one in a long description.

**Field boosts:** a match in `name` counts 3×, in `category` or `brand` 2×, in `description` 1×.

**Text analysis:** the English analyzer lowercases, removes stop words and stems, so "hike" matches "Hiking" and "hikes".

**Filters** (`category`, `in_stock`) narrow the results without changing scores. `category` is an exact match: `Outdoors` works, `outdoors` doesn't.

Example results on the 15-product sample catalog:

| Query | Top results |
|---|---|
| `waterproof boots` | Summit Waterproof Hiking Boots (14.9), Basecamp 2-Person Tent (1.8) |
| `rain jacket` | StormShield Rain Jacket (16.0) |
| `coat` with `in_stock=true` | nothing: the only coat is sold out |

### Where keyword search fails

BM25 matches **words**, not meaning. Relevant products are missed when they're described in different words (sample catalog):

| Query | Missed product | Why |
|---|---|---|
| `earphones` | PocketBeat Earbuds, QuietWave Headphones | No shared word |
| `parka` | Alpine Down Winter Coat | No shared word |
| `trainers` | TrailRunner 5 Running Shoes | No shared word |
| `waterproof` | StormShield Rain Jacket | Its description says "keeps rain out" |

These are kept as tests. Semantic search fixes some of them, measured below.

### Semantic (vectors)

A local model, [all-MiniLM-L6-v2](https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2), turns each product's name, category and description into 384 numbers (an **embedding**). Texts with similar meaning get vectors pointing in similar directions. A query is embedded the same way, and Elasticsearch returns the products with the highest **cosine similarity**, using an HNSW graph (approximate nearest neighbours, exact at this size).

- Vectors are normalized to length 1 and stored as a `dense_vector` field next to the text fields: one index, one write path, no second database.
- Filters run **inside** the kNN search, so asking for 5 in-stock products returns 5 in-stock products, not "the 5 nearest, minus the sold-out ones".
- kNN always has a nearest neighbour, even for nonsense. A minimum cosine similarity of 0.25 drops unrelated results. It was picked from measured scores: nonsense queries ("zzzzqqq", "dog food", "car tyres") scored 0.15–0.28 against their closest product, real matches 0.29–0.78. It's a precision/recall dial: higher drops more junk and more weak true matches, such as "trainers" (0.29).

### Hybrid (rank fusion)

Runs both searches and merges them with **reciprocal rank fusion**: each product scores `1/(60 + rank)` in each list, summed. RRF uses positions only, so BM25 scores (0 to ~20) and cosine scores (−1 to 1) never have to be put on the same scale. A product near the top of both lists wins. One found by only one method still appears. Implemented in Python, about 15 lines, rather than with Elasticsearch's built-in `rrf` retriever.

### Evaluation on real queries (WANDS)

```bash
uv run python -m scripts.evaluate --dataset wands --k 10
```

480 real customer queries against the full 42,994-product catalog, scored with WANDS's human labels (Exact = 2, Partial = 1, Irrelevant = 0). NDCG@10 uses all three grades; precision, recall and MRR count only Exact matches.

| Mode | NDCG@10 | Precision@10 | Recall@10 | MRR | p50 latency | p95 latency |
|---|---|---|---|---|---|---|
| keyword | 0.698 | 0.345 | 0.212 | 0.532 | 4.0 ms | 8.6 ms |
| semantic | 0.658 | 0.336 | 0.199 | 0.512 | 11.6 ms | 19.6 ms |
| hybrid | **0.724** | **0.366** | **0.215** | **0.545** | 16.5 ms | 21.0 ms |

Latency is measured in-process from the eval script (Elasticsearch in Docker, query embedding on CPU), not over HTTP.

**What the numbers say:**
- **Hybrid wins on every quality metric**, +3.7% NDCG over keyword, for about 4× the latency (16.5 vs 4.0 ms at p50).
- **On real queries, keyword beats semantic.** That's the reverse of the 15-query hand-written set below, where most queries were synonyms and described needs, which favour vectors. Real shoppers mostly type product words ("salon chair", "turquoise pillows"), which BM25 handles well. This is why evaluating on real queries matters: the toy set overstated semantic search.
- **Recall@10 looks low (~0.21) because the median query has 10 Exact products and up to hundreds**: 10 results can't cover them. NDCG and MRR are the useful numbers.
- **101 of the 480 queries have no Exact-labelled product**, so they score 0 on MRR in every mode. Of the 169 keyword "misses", 68 are real misses.
- **Unjudged products count as irrelevant.** WANDS labels a median of 215 products per query, so a relevant product that nobody labelled lowers the score. This penalises modes that surface different products than the ones that were labelled, which may slightly understate semantic search.

**Next steps this eval makes measurable:** tune field boosts and `SEMANTIC_MIN_SIMILARITY` on WANDS (with a held-out split to avoid overfitting), try a larger embedding model, and add product features (material, dimensions) to the indexed text.

### Evaluation on the sample catalog (15 hand-written queries)


[`eval/golden.csv`](eval/golden.csv) has 15 queries, each with hand-labelled relevant products, written before looking at results. They mix exact names, a brand, synonyms, and needs described in plain language.

```bash
CATALOG_SOURCE=sample uv run python -m app.loader --force
uv run python -m scripts.evaluate --dataset golden --k 5 --per-query
```

| Mode | Precision@5 | Recall@5 | MRR | Queries with no relevant hit |
|---|---|---|---|---|
| keyword | 0.19 | 0.73 | 0.63 | 4 of 15 |
| semantic | 0.19 | 0.79 | **0.83** | 2 of 15 |
| hybrid | **0.24** | **0.86** | **0.83** | **1 of 15** |

- **Recall@5:** share of the relevant products found in the top 5.
- **MRR** (mean reciprocal rank): 1 if the first relevant result is ranked first, ½ if second, and so on, averaged over queries.
- **Precision@5:** share of the top 5 that is relevant. It looks low for every mode because most queries have only 1–2 relevant products out of 15, so even a perfect ranking scores 0.2–0.4. Recall and MRR are the more useful numbers here.

Where each mode wins:

| Query | keyword | semantic | hybrid |
|---|---|---|---|
| `earphones` | nothing | both headphones, top 2 | both, top 2 |
| `trainers` | nothing | running shoes first | running shoes first |
| `something to keep me dry in a storm` | rain jacket 2nd, after the coffee maker | rain jacket 1st | rain jacket 1st |
| `Northpeak` (brand) | all 4 products | nothing | all 4 products |
| `cold weather clothing` | winter coat 2nd | winter coat 1st | winter coat 2nd |
| `parka` | nothing | nothing | nothing |

**What the numbers say:** semantic search wins on synonyms and described needs. Keyword search wins on brand names and exact terms, which a sentence model barely represents. Hybrid keeps both kinds of win and misses only one query. It can also pull a correct semantic #1 down to #2 when BM25 strongly prefers something else ("cold weather clothing").

**Limits:** 15 products and 15 queries, so one query moves recall by about 0.07. Labels are binary and written by one person. That's why the project moved to WANDS: on 480 real queries the ranking of keyword vs semantic flips (see above). "parka" fails in all three modes: the model doesn't place it near "down winter coat". A larger model or adding synonyms at index time are the options to test.

**Latency on the sample catalog** (`waterproof boots`, 1,000 requests after 100 warm-up, Docker on a MacBook; WANDS latencies are in the table above):

| Mode | p50 | p95 | p99 |
|---|---|---|---|
| keyword | 2.9 ms | 6.3 ms | 9.3 ms |
| semantic | 9.4 ms | 30.8 ms | 48.8 ms |
| hybrid | 9.9 ms | 29.7 ms | 45.8 ms |

Nearly all the extra time is embedding the query: timed alone inside the container, it takes 6.9 ms at p50 and 25.7 ms at p95 (3.6 ms / 4.2 ms natively on the Mac, where PyTorch isn't sharing Docker's CPUs). Hybrid costs barely more than semantic because the BM25 query is cheap. Caching query embeddings would help for repeated searches.

## Performance

`GET /products/{id}`, 5,000 sequential requests over one keep-alive connection, after 500 warm-up requests. Measured on a MacBook (Apple Silicon) with Postgres and Redis in local Docker containers, 15 products. Each figure is the median of 4 runs, with cache-on and cache-off runs alternating to reduce noise.

At 43k products (WANDS, one quick run of 500 requests cycling through 100 IDs, the benchmark now reads IDs from the catalog): HTTP p50 0.81 ms, p95 1.70 ms; in-process Postgres lookup p50 0.60 ms vs Redis 0.20 ms. A primary key lookup barely slows down as the table grows, because the index depth grows logarithmically.

### Where the time went

The first measurement showed the cache made **no measurable difference** end to end: p50 was 1.45 ms without it and 1.42 ms with it. The lookup itself is fast (Postgres p50 0.42 ms, Redis p50 0.15 ms, measured in-process), so most of each request was spent elsewhere. A bare FastAPI endpoint showed where:

| Minimal endpoint, no database | p50 |
|---|---|
| `async def` | 0.16 ms |
| plain `def` | 0.39 ms |

FastAPI runs every plain `def` route **and dependency** in a thread pool, and each hand-off cost about 0.23 ms. This API had three per request: the route plus two dependencies.

### Optimizations, measured one at a time (cache on, Redis hit)

| Step | p50 | p95 | p99 |
|---|---|---|---|
| Starting point | 1.42 ms | 2.56 ms | 4.19 ms |
| Serve cached JSON bytes directly (skip parse, validate, re-serialize) | 1.35 ms | 2.32 ms | 3.86 ms |
| `uvicorn[standard]` (uvloop event loop, httptools parser) | 1.08 ms | 1.72 ms | 3.29 ms |
| `async def` dependencies, removing two thread-pool hand-offs | **0.70 ms** | **1.49 ms** | **2.34 ms** |
| **Total change** | **−50%** | **−42%** | **−44%** |

### Cache on vs off, after the optimizations

| | p50 | p95 | p99 |
|---|---|---|---|
| Cache off (Postgres) | 0.80 ms | 1.57 ms | 2.62 ms |
| Cache on (Redis hit) | 0.70 ms | 1.49 ms | 2.34 ms |

**What the numbers mean:** framework overhead, not data access, was the bottleneck. Removing it cut latency in half and made the cache's effect visible (−12% at p50). The cache would matter more in production, where the database is on another machine, under real load, and running heavier queries than a primary-key lookup on 15 rows.

**Next step, not done yet:** making the route itself `async`, with async Postgres and Redis clients, would remove the last thread-pool hand-off, about 0.2 ms by the measurement above. It would also stop concurrent requests from being limited by the thread pool's size. That's a larger change, deferred until a load test shows it's needed.

**What this doesn't measure:** concurrent users, throughput (requests per second), or network distance between services.

Reproduce:

```bash
uv run python -m scripts.benchmark http --url http://localhost:8000
uv run python -m scripts.benchmark component
```

## Project layout

```
app/
  main.py         # HTTP routes, status codes, connection pool lifecycle
  models.py       # Product schema and validation rules
  repository.py   # data access: SQL queries
  config.py       # typed settings from environment variables
  db.py           # connection pool
  cache.py        # Redis cache-aside helper that falls back when Redis is down
  auth.py         # X-API-Key check for writes, constant-time, fails closed
  ratelimit.py    # per-IP fixed-window search limit, counted in Redis
  search.py       # Elasticsearch mappings, indexing, keyword, kNN and hybrid (RRF) search
  embeddings.py   # local embedding model, loaded once per process
  loader.py       # CSV → validate → sync Postgres → invalidate cache → index; skips unchanged catalogs
  wands.py        # fetch WANDS at a pinned commit, verify hashes, convert to the app's schema
scripts/
  benchmark.py    # latency measurements
  evaluate.py     # NDCG@k, precision@k, recall@k, MRR and latency per search mode
eval/
  golden.csv      # hand-labelled queries and relevant products
sql/
  schema.sql      # products table with constraints
data/
  products.csv    # synthetic sample catalog (15 products), used by tests and CI
  wands/          # fetched WANDS files + converted catalog (git-ignored)
tests/
  conftest.py     # fresh database and empty cache per test
  test_api.py
  test_cache.py
  test_search.py
  test_semantic.py
  test_config.py
  test_loader.py
  test_auth.py
  test_ratelimit.py
  test_rrf.py
  test_wands.py
```

Routes only call `repository.py`. When storage moved from a JSON file to Postgres, the routes and API responses stayed the same.

## Decisions & trade-offs

**Real public data (WANDS), with synthetic price and stock.** A 15-product catalog can't show how search behaves at scale, and 15 hand-written queries can't measure it. WANDS gives 43k real products and 480 real queries with human labels, under an MIT license. It has no prices, stock or brands: price and stock are generated from a fixed seed per product, so every run gives the same values, and they are labelled synthetic everywhere. With no brands, the brand field and its search boost do nothing on this catalog.

**Fetched from a pinned commit and checked by SHA-256, not committed to git.** The files are ~96 MB, too big for the repo. Pinning a commit and checking hashes makes every machine load the exact same bytes, and a changed or corrupt download fails instead of silently changing results.

**The loader skips an unchanged catalog.** Embedding 43k products takes minutes, so re-running it on every `docker compose up` would be painful. The loader keys each load on the file's SHA-256 plus the embedding model and index name, and also checks that Postgres and Elasticsearch still hold the expected number of products, so a wiped volume still triggers a reload. `--force` reloads anyway.

**Embed and index in batches of 500, with a long timeout for bulk requests.** Embedding all 43k at once would hold ~400 MB of Python floats. The API keeps its 2-second Elasticsearch timeout, because a slow search should fail fast, but a bulk request with 500 vectors can legitimately take longer, so the loader uses 120 seconds.

**Keyset pagination on `/products`, not offset.** `WHERE id > :after ORDER BY id LIMIT n` uses the primary key index, so page 800 is as fast as page 1. `OFFSET 40000` makes Postgres read and discard 40,000 rows. The cost: no jumping to an arbitrary page number, which a product API rarely needs. One extra row is fetched to know whether there's a next page without a `COUNT(*)`.

**Tests and CI use the 15-product sample, not WANDS.** Tests need known products and exact expected results, and CI shouldn't depend on a 96 MB download. WANDS is used for the local stack and for evaluation.

**Plain SQL with psycopg, not an ORM.** Two queries and one upsert are easy to read as SQL, and the queries the database runs are exactly what's in the code. The cost: no automatic migrations or model-to-table mapping. If the schema grows, SQLAlchemy plus Alembic for migrations would be worth it.

**The catalog file is a full snapshot: upsert, then delete what's missing.** Rows are upserted on product ID (`INSERT … ON CONFLICT DO UPDATE`), so re-running never duplicates, and products no longer in the file are deleted, all in one transaction. The risk: a valid but truncated file would delete most of the catalog. Row validation catches malformed files, not short ones. A real supplier feed would add a guard, such as refusing to delete more than a few percent of products without a flag, or soft deletes.

**All-or-nothing load in one transaction.** If any row is invalid, nothing changes and the previous catalog keeps serving. That's right for a small catalog we own. For a large supplier feed, one bad row shouldn't block a million good ones: there we'd load the valid rows, quarantine the bad ones, and alert.

**Validate in both Pydantic and Postgres.** Pydantic gives clear error messages with line numbers before anything is written. Postgres `CHECK` constraints protect the data from any other writer, such as a manual SQL fix or a future service. The cost is keeping the two sets of rules in sync.

**Money as `NUMERIC(10, 2)` in Postgres.** Exact decimal storage, unlike floating point. The API still returns prices as JSON numbers.

**Connection pool (1–5 connections) opened at startup.** Opening a Postgres connection takes a network round trip and authentication. Reusing pooled connections avoids that on every request, and the cap protects the database from too many connections.

**Startup order with healthchecks.** Compose waits for Postgres to report healthy, runs the loader, and starts the API only if the load succeeds. Without this, the API could start before the database is ready.

**Reject unknown fields (`extra="forbid"`).** A typo like `prcie` in the CSV header fails loudly instead of being silently dropped. The cost: adding a field needs a schema change first.

**Cache hits are served as stored JSON, without validation.** That skips three steps on every hit. The risk: if `Product`'s fields change, old cache entries would be returned in the old shape. Bumping the version in the cache key (`product:v1:…`) on any schema change makes old entries unreachable, and the TTL clears them out.

**Postgres is the source of truth; Elasticsearch is a rebuildable copy.** Writes go to Postgres first. The search index is updated afterwards and can always be rebuilt by re-running the loader. Search results may be briefly out of date, but the data is never lost. Pages that must be exact, like checkout, read price and stock from Postgres.

**Keep the index in sync with a dual write, not a change stream.** `PATCH` updates Postgres, then re-indexes that one document. If indexing fails, the request still succeeds, the error is logged, and search shows the old values until the next loader run. That's simple and fine at this scale. The robust alternatives are an outbox table or change data capture (Debezium reading the Postgres log into a queue), which guarantee every change reaches the index, at the cost of more infrastructure.

**Explicit mappings with `dynamic: strict`.** Search fields are `text` with the English analyzer. Filter fields are `keyword` for exact matching, with a `.text` sub-field so they're searchable too. Prices are `scaled_float`, stored as cents. Strict mode rejects any document with unexpected fields, instead of letting Elasticsearch guess a type.

**`best_fields` with a 0.3 tie-breaker.** The score comes mostly from the best-matching field, plus 30% of the others. A product matching "rain jacket" in its name isn't outscored by one that mentions "rain" in several fields. The boost values (3×, 2×, 1×) are reasonable starting points, not yet tuned. The golden query set makes tuning measurable, but 15 queries are too few to tune against without overfitting.

**Filters in `filter`, not `must`.** Filters don't affect scoring and Elasticsearch can cache them, so they're faster and the ranking only reflects the query text.

**Search fails with 503, without falling back to Postgres.** A `LIKE '%boots%'` fallback would return unranked, unstemmed results that behave differently from normal search, which is more confusing than a clear "temporarily unavailable".

**One shard, no replicas.** Right for 15 products and a single local node. Production would use replicas for availability and size shards by data volume.

**Docker image installs dependencies before copying code.** Docker caches each layer, so changing code doesn't reinstall packages. uv's download cache lives in a build cache mount, so it never ends up in the image. The app runs as a non-root user. Image size: 2.27 GB on `python:3.13-slim`, up from 454 MB before vector search. PyTorch alone is about 700 MB, even as the CPU-only build.

**CPU-only PyTorch on Linux.** The default Linux PyTorch wheels bundle CUDA (GPU) libraries worth several GB. `pyproject.toml` points uv at PyTorch's CPU index for Linux only, so Docker and CI get the small build and macOS keeps the normal one. A query embedding with this model takes a few milliseconds on CPU, so a GPU isn't needed. To shrink the image further, an ONNX runtime (for example `fastembed`) can replace PyTorch, at the cost of a different library and model format.

**The embedding model is baked into the image.** Downloading it at container start would add seconds, depend on Hugging Face being reachable, and could silently fetch a different version. The image sets `HF_HUB_OFFLINE=1`, so the container only uses its own copy.

**A small local model, not an embedding API.** all-MiniLM-L6-v2 is free, runs offline, and keeps query text on our own machines. The cost is quality: larger or hosted models handle rare words like "parka" better. The eval script makes switching measurable: change `EMBEDDING_MODEL`, re-run the loader, re-run the eval.

**Vectors in Elasticsearch, not a separate vector database.** At this size one system handles text, vectors and filters, with one write path. A dedicated vector database (pgvector, Qdrant) becomes worth it with tens of millions of vectors or when vector search needs to scale separately from text search.

**Full float vectors with plain HNSW.** Elasticsearch quantizes vectors by default (int8 or BBQ) to save memory. With 15 products memory doesn't matter, and full precision keeps the eval exact. At millions of products, quantization cuts memory several times over for a small recall loss, worth measuring with the same golden set.

**Rank fusion in Python, with k = 60.** Hybrid runs two ordinary queries (50 candidates each) and fuses them in a pure function, so it's unit-tested without Elasticsearch and works the same on any Elasticsearch version. The cost is two round trips, and a product outside the top 50 of both lists can't appear. k = 60 is the value from the original RRF paper: it flattens rank differences, so agreement between the two lists counts for more than a single first place (a unit test shows a small k flipping that). It is not tuned; the golden set is too small to tune it without overfitting.

**Semantic search degrades, keyword search doesn't.** If the model fails to load, the API still starts, logs the error, and keyword search keeps working. Semantic and hybrid return 503. The loader, by contrast, fails if the model can't load, so the index never ends up half-built with no vectors.

**`PATCH` re-embeds the product.** Indexing replaces the whole document, so the vector is sent again. That costs a few milliseconds per update. A partial update could skip it while only price and stock can change, but then a future name change would leave a stale vector.

**Configuration from the environment, validated with pydantic-settings.** No connection strings or credentials in the Python code, following the twelve-factor app approach: the same image runs anywhere, with config injected at runtime. `DATABASE_URL` has no default on purpose, so a misconfigured deployment fails at startup instead of quietly connecting to the wrong database. Tuning values such as pool sizes have safe defaults. Compose's `retail`/`retail` defaults are for local development only; a real deployment would supply `DATABASE_URL` from a secret manager.

**Cache-aside with Redis on `GET /products/{id}`.** The app reads Redis first and falls back to Postgres on a miss, then stores the result. Only accessed products take up cache space, and a Redis outage degrades speed, not correctness. The cost: the first read of each product is a miss, and the code has to handle invalidation itself.

**Delete the key on write, don't update it.** `PATCH` commits to Postgres first, then deletes the cache key, and the next read fills it again. Writing the new value into the cache instead can race: two concurrent updates can leave the older value cached. Deleting after commit avoids that. A rare race remains, where a slow read re-caches data from just before the update. The TTL limits how long that can last.

**TTL of 5 minutes as a safety net.** Writes through the API and the loader invalidate immediately. The TTL only catches writes that bypass both, like a manual SQL fix, which can be stale for up to 5 minutes. A shorter TTL means fewer stale reads but more misses. For prices, 5 minutes is a reasonable worst case. Checkout should always read price and stock from Postgres.

**Redis failures never fail a request.** A 200 ms timeout, then fall back to Postgres and log a warning. Caching is an optimization, so when Redis is down the site is slower but still up. The risk: if Redis is down for long, every request goes to Postgres, which then needs enough capacity for the full load.

**Cache single products only, not `/products` or 404s.** Single-product reads are the hot path and easy to invalidate by key. A cached full list would need invalidating on every change to any product. Not caching 404s means a product created later shows up immediately. The cost is that repeated lookups of a missing ID always reach Postgres.

**One admin API key for writes, checked in constant time, failing closed.** `PATCH` changes prices, so it needs `X-API-Key`. The comparison uses `secrets.compare_digest`, so response time doesn't reveal how many characters matched. If no key is configured, including Compose's empty default, every write is refused rather than allowed. A single shared key is enough for one internal admin; several clients would need per-client keys (stored hashed, revocable) or OAuth.

**Search rate limit: fixed one-minute window per client IP, counted in Redis.** Each search runs `INCR` on `ratelimit:search:<ip>:<minute>` and sets a 60-second expiry, in one round trip. `INCR` is atomic, so several API processes share one correct count, which an in-memory counter per process couldn't do. Only `/search` is limited, because it's the expensive endpoint (query embedding + kNN). Trade-offs: a fixed window allows up to 2× the limit across a window boundary (59 s and 61 s). A sliding window or token bucket smooths that at the cost of more Redis work. If Redis is down the limit is skipped (fail open), the same choice as the cache: an availability bug in a protection layer shouldn't take search down. Client identity is the connection's IP only, since `X-Forwarded-For` can be forged by clients. Behind a proxy, the real IP would come from a header only that proxy sets. IPv6 clients are grouped by /64, since one user typically controls a whole block.

**Postgres 18.** The current major version, so a new project starts with the longest support window.

**`GET /products` returns everything, with no pagination.** Fine for 15 items. With a large catalog this needs `limit`/`offset` or cursor pagination.
