# Retail Search Platform

[![CI](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/ci.yml)

A product search backend for an online store, built step by step: a REST API over a product catalog, then a database, caching, keyword and vector search, and an AI shopping assistant.

All product data is synthetic.

## Architecture

```
data/products.csv ──► loader (validate + upsert) ──► Postgres  (source of truth)
                              ├─ invalidate ──► Redis
                              └─ bulk index ──► Elasticsearch

client ──► FastAPI ── GET /products/{id} ──► Redis, on miss Postgres   (cache-aside)
                  ├── PATCH /products/{id} ─► Postgres, delete Redis key, re-index document
                  └── GET /search?q= ───────► Elasticsearch (BM25)
```

## Run it

### With Docker (recommended)

```bash
docker compose up --build
```

This starts Postgres, Redis and Elasticsearch, runs the loader once to load and index the catalog, then starts the API after the load succeeds. Elasticsearch needs about 1 GB of memory available to Docker.

Open http://localhost:8000/docs for interactive API docs.

### Locally

Requires [uv](https://docs.astral.sh/uv/) and Docker for Postgres.

```bash
uv sync
echo 'DATABASE_URL=postgresql://retail:retail@localhost:5432/retail' > .env
echo 'REDIS_URL=redis://localhost:6379/0' >> .env
echo 'ELASTICSEARCH_URL=http://localhost:9200' >> .env
docker compose up -d db redis elasticsearch
uv run python -m app.loader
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
| `CATALOG_CSV` | `data/products.csv` | Default file for the loader |
| `REDIS_URL` | unset | Redis for caching. Unset disables the cache |
| `CACHE_TTL_SECONDS` | `300` | How long a cached product lives |
| `REDIS_TIMEOUT_SECONDS` | `0.2` | Give up on Redis and fall back to Postgres after this |
| `ELASTICSEARCH_URL` | unset | Elasticsearch for `/search`. Unset disables search (503) and indexing |
| `SEARCH_INDEX` | `products` | Index name |
| `ELASTICSEARCH_TIMEOUT_SECONDS` | `2` | Request timeout for Elasticsearch |

Docker Compose builds `DATABASE_URL` from `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`, with local defaults of `retail`. `POSTGRES_PORT` and `API_PORT` change the host ports if 5432 or 8000 are taken.

## Loading data

`data/products.csv` is the source feed. To reload after editing it:

```bash
docker compose run --rm loader
```

To load a different file locally: `uv run python -m app.loader --csv path/to/file.csv`.

The loader:
1. Validates every row with the `Product` model and reports **all** bad rows at once, with line numbers.
2. Rejects duplicate IDs.
3. Upserts every row in a single transaction, so either the whole file loads or nothing changes.

Running it again is safe: rows are updated in place, never duplicated. After the Postgres commit, it deletes the cached copies of every loaded product, so changed prices show up immediately, then bulk-indexes all products into Elasticsearch, using the product ID as the document ID so re-indexing never duplicates.

## Tests

```bash
docker compose up -d db redis elasticsearch
uv run pytest
```

55 tests, most against real Postgres 18, Redis 8 and Elasticsearch 9:
- **API:** list, lookup, 404, out-of-stock items, and changes in the database showing up through the API.
- **Loader:** bad prices, negative stock, empty names, wrong types, unknown columns, duplicate IDs, all errors reported together, loading twice is idempotent, upserts update existing rows.
- **Database:** the `CHECK` constraint rejects a negative price, even when inserted directly.
- **Caching:** miss then hit, TTL set, a direct database write stays hidden until invalidation, `PATCH` deletes the key, 404s aren't cached, Redis down still serves from Postgres, cache disabled.
- **Updates:** partial `PATCH`, 404 for unknown IDs, and 422 for empty bodies, invalid values or fields that can't be changed.
- **Search:** best match first, scores in descending order, stemming, category and in-stock filters, exact-match category, `size` vs `total`, `PATCH` changes showing up in search, 422 for empty or oversized requests, 503 when Elasticsearch is down or not configured.
- **Known gap, kept as a test:** queries that share no words with relevant products ("earphones", "parka", "trainers") return nothing.
- **Configuration:** `DATABASE_URL` is required, non-Postgres URLs and invalid pool sizes are rejected.

CI type-checks with pyright, runs the tests against Postgres, Redis and Elasticsearch service containers, then starts the full compose stack and smoke-tests the API, including a cache hit and a search.

## API

| Method | Path | Returns |
|--------|------|---------|
| GET | `/products` | All products, ordered by ID |
| GET | `/products/{id}` | One product, or `404`. Header `X-Cache: HIT`, `MISS` or `BYPASS` |
| PATCH | `/products/{id}` | Update `price` and/or `stock`. Returns the updated product |
| GET | `/search?q=` | Products ranked by relevance. Optional `category`, `in_stock=true`, `size` (1–50, default 10) |

```bash
curl -i localhost:8000/products/P001
curl -X PATCH localhost:8000/products/P001 -H 'Content-Type: application/json' -d '{"price": 99.0}'
curl 'localhost:8000/search?q=waterproof+boots&in_stock=true'
```

## Search

Keyword search in Elasticsearch, ranked by **BM25**, Elasticsearch's default scoring. A product scores higher when the query's words:
- appear more often in it, with diminishing returns,
- are rare across the catalog, so "waterproof" counts for more than "for",
- appear in a shorter field, so a match in a 4-word name beats one in a long description.

**Field boosts:** a match in `name` counts 3×, in `category` or `brand` 2×, in `description` 1×.

**Text analysis:** the English analyzer lowercases, removes stop words and stems, so "hike" matches "Hiking" and "hikes".

**Filters** (`category`, `in_stock`) narrow the results without changing scores. `category` is an exact match: `Outdoors` works, `outdoors` doesn't.

Example results:

| Query | Top results |
|---|---|
| `waterproof boots` | Summit Waterproof Hiking Boots (14.9), Basecamp 2-Person Tent (1.8) |
| `rain jacket` | StormShield Rain Jacket (16.0) |
| `coat` with `in_stock=true` | nothing: the only coat is sold out |

### Where keyword search fails

BM25 matches **words**, not meaning. Relevant products are missed when they're described in different words:

| Query | Missed product | Why |
|---|---|---|
| `earphones` | PocketBeat Earbuds, QuietWave Headphones | No shared word |
| `parka` | Alpine Down Winter Coat | No shared word |
| `trainers` | TrailRunner 5 Running Shoes | No shared word |
| `waterproof` | StormShield Rain Jacket | Its description says "keeps rain out" |

These are kept as tests. Vector search, which matches by meaning, is the planned fix, measured against BM25 on a fixed set of queries.

## Performance

`GET /products/{id}`, 5,000 sequential requests over one keep-alive connection, after 500 warm-up requests. Measured on a MacBook (Apple Silicon) with Postgres and Redis in local Docker containers, 15 products. Each figure is the median of 4 runs, with cache-on and cache-off runs alternating to reduce noise.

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
  search.py       # Elasticsearch mappings, bulk indexing, BM25 query
  loader.py       # CSV → validate → upsert into Postgres → invalidate cache
scripts/
  benchmark.py    # latency measurements
sql/
  schema.sql      # products table with constraints
data/
  products.csv    # synthetic catalog (15 products)
tests/
  conftest.py     # fresh database and empty cache per test
  test_api.py
  test_cache.py
  test_search.py
  test_config.py
  test_loader.py
```

Routes only call `repository.py`. When storage moved from a JSON file to Postgres, the routes and API responses stayed the same.

## Decisions & trade-offs

**Plain SQL with psycopg, not an ORM.** Two queries and one upsert are easy to read as SQL, and the queries the database runs are exactly what's in the code. The cost: no automatic migrations or model-to-table mapping. If the schema grows, SQLAlchemy plus Alembic for migrations would be worth it.

**Upsert on product ID (`INSERT … ON CONFLICT DO UPDATE`).** The loader can be re-run after a crash or after editing the CSV, with no duplicates and no "already exists" errors. The cost: rows removed from the CSV are not deleted from the database. A full sync would need a delete step or soft deletes.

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

**`best_fields` with a 0.3 tie-breaker.** The score comes mostly from the best-matching field, plus 30% of the others. A product matching "rain jacket" in its name isn't outscored by one that mentions "rain" in several fields. The boost values (3×, 2×, 1×) are reasonable starting points, not yet tuned: tuning needs a set of judged queries, which comes with the vector search comparison.

**Filters in `filter`, not `must`.** Filters don't affect scoring and Elasticsearch can cache them, so they're faster and the ranking only reflects the query text.

**Search fails with 503, without falling back to Postgres.** A `LIKE '%boots%'` fallback would return unranked, unstemmed results that behave differently from normal search, which is more confusing than a clear "temporarily unavailable".

**One shard, no replicas.** Right for 15 products and a single local node. Production would use replicas for availability and size shards by data volume.

**Docker image installs dependencies before copying code.** Docker caches each layer, so changing code doesn't reinstall packages. The app runs as a non-root user. Image size: 454 MB on `python:3.13-slim`.

**Configuration from the environment, validated with pydantic-settings.** No connection strings or credentials in the Python code, following the twelve-factor app approach: the same image runs anywhere, with config injected at runtime. `DATABASE_URL` has no default on purpose, so a misconfigured deployment fails at startup instead of quietly connecting to the wrong database. Tuning values such as pool sizes have safe defaults. Compose's `retail`/`retail` defaults are for local development only; a real deployment would supply `DATABASE_URL` from a secret manager.

**Cache-aside with Redis on `GET /products/{id}`.** The app reads Redis first and falls back to Postgres on a miss, then stores the result. Only accessed products take up cache space, and a Redis outage degrades speed, not correctness. The cost: the first read of each product is a miss, and the code has to handle invalidation itself.

**Delete the key on write, don't update it.** `PATCH` commits to Postgres first, then deletes the cache key, and the next read fills it again. Writing the new value into the cache instead can race: two concurrent updates can leave the older value cached. Deleting after commit avoids that. A rare race remains, where a slow read re-caches data from just before the update. The TTL limits how long that can last.

**TTL of 5 minutes as a safety net.** Writes through the API and the loader invalidate immediately. The TTL only catches writes that bypass both, like a manual SQL fix, which can be stale for up to 5 minutes. A shorter TTL means fewer stale reads but more misses. For prices, 5 minutes is a reasonable worst case. Checkout should always read price and stock from Postgres.

**Redis failures never fail a request.** A 200 ms timeout, then fall back to Postgres and log a warning. Caching is an optimization, so when Redis is down the site is slower but still up. The risk: if Redis is down for long, every request goes to Postgres, which then needs enough capacity for the full load.

**Cache single products only, not `/products` or 404s.** Single-product reads are the hot path and easy to invalidate by key. A cached full list would need invalidating on every change to any product. Not caching 404s means a product created later shows up immediately. The cost is that repeated lookups of a missing ID always reach Postgres.

**`PATCH` has no authentication yet.** Fine for a local demo. A real deployment would need auth before allowing price changes.

**Postgres 18.** The current major version, so a new project starts with the longest support window.

**`GET /products` returns everything, with no pagination.** Fine for 15 items. With a large catalog this needs `limit`/`offset` or cursor pagination.
