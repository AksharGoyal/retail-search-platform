# Running, loading data, configuration, tests

## Run without Docker for the app

Needs [uv](https://docs.astral.sh/uv/). Postgres, Redis and Elasticsearch still run in Docker.

```bash
uv sync
echo 'DATABASE_URL=postgresql://retail:retail@localhost:5432/retail' > .env
echo 'REDIS_URL=redis://localhost:6379/0' >> .env
echo 'ELASTICSEARCH_URL=http://localhost:9200' >> .env
docker compose up -d db redis elasticsearch
CATALOG_SOURCE=wands uv run python -m app.loader   # leave CATALOG_SOURCE out for the 15-product sample
uv run uvicorn app.main:app --reload
```

## Loading data

```bash
docker compose run --rm loader            # reload if the catalog changed
docker compose run --rm loader --force    # reload even if it didn't
```

Locally: `uv run python -m app.loader [--csv path/to/file.csv] [--force]`.

**With `CATALOG_SOURCE=wands`, [`app/wands.py`](../app/wands.py) first:**
1. Fetches `product.csv`, `query.csv` and `label.csv` from a pinned WANDS commit, unless a cached copy with the right SHA-256 exists. A bad download fails before replacing anything.
2. Converts products to this app's schema: ID `W<product_id>`, first product class as category (else the last level of the category path), description plus color and style, generated price (median ~$150) and stock (~10% out of stock), empty brand.

**Then the loader:**
1. **Skips** if this exact file, model and index were the last completed load and both Postgres and Elasticsearch still hold that many products. Before skipping, it re-indexes any product whose search update failed after a `PATCH`, from its current row in Postgres.
2. **Validates** every row and reports all bad rows at once, with line numbers. Rejects duplicate IDs.
3. **Syncs Postgres in one transaction:** upserts every row, deletes products no longer in the file.
4. **Invalidates** the cache for every loaded or removed product.
5. **Embeds and indexes** into Elasticsearch in batches of 500, then removes deleted products from the index.
6. **Records the load** only after everything succeeded. The previous record is cleared in the same transaction as step 3, so after a failed load no catalog counts as loaded and the next run does a full load.

**Timings (MacBook):**

| Step | Time |
|---|---|
| Fetch WANDS (~96 MB) | once per machine or Docker volume |
| Convert + validate 42,994 rows | ~6 s |
| Full load with the model on the Mac GPU (`EMBEDDING_DEVICE=mps`, native) | 222 s |
| Embedding speed, CPU vs Mac GPU | 141 vs 448 products/s (~5 min on CPU) |
| Re-run with an unchanged catalog | 2 s (skipped) |

Docker can't use the Mac GPU, so the first load in Compose takes several minutes.

## Configuration

Environment variables, or a local `.env` file (git-ignored). Validated at startup: a missing or malformed value fails immediately.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | **required** | Postgres connection string |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | `1` / `5` | Connection pool size |
| `DB_POOL_TIMEOUT_SECONDS` | `10` | Wait for a free connection |
| `CATALOG_SOURCE` | `sample` (`wands` in Compose) | `wands`: 43k real products. `sample`: 15-product test catalog |
| `CATALOG_CSV` | `data/products.csv` | The sample catalog file |
| `WANDS_DIR` | `data/wands` | Fetched WANDS files and converted catalog (git-ignored) |
| `REDIS_URL` | unset | Redis for cache and rate limit. Unset disables both |
| `CACHE_TTL_SECONDS` | `300` | Cached product lifetime |
| `REDIS_TIMEOUT_SECONDS` | `0.2` | Give up on Redis after this |
| `ELASTICSEARCH_URL` | unset | Needed for `/search`. Unset: search returns 503 |
| `SEARCH_INDEX` | `products` | Index name |
| `ELASTICSEARCH_TIMEOUT_SECONDS` | `2` | Search request timeout |
| `SEMANTIC_SEARCH_ENABLED` | `true` | `false`: semantic and hybrid return 503 |
| `EMBEDDING_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Local embedding model |
| `EMBEDDING_DEVICE` | `cpu` | `mps` uses the Mac GPU (outside Docker) |
| `SEMANTIC_MIN_SIMILARITY` | `0.25` | Cosine similarity below this counts as unrelated |
| `HYBRID_CANDIDATES` | `50` | Results taken from each mode before fusing |
| `RRF_K` | `60` | Rank fusion constant |
| `ADMIN_API_KEY` | unset | Needed for `PATCH`. Unset or empty: writes refused |
| `SEARCH_RATE_LIMIT_PER_MINUTE` | `60` | Searches per client IP per minute. `0` disables |
| `LLM_PROVIDER` | `local` | `local`: small model in-process. `api`: any OpenAI-compatible API |
| `LLM_LOCAL_MODEL` | `Qwen/Qwen2.5-0.5B-Instruct` | Model for `local` (baked into the Docker image) |
| `LLM_DEVICE` | `cpu` | `mps` uses the Mac GPU (outside Docker) |
| `LLM_MAX_NEW_TOKENS` | `160` | Longest answer the model may write |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | Hugging Face router / `google/gemma-3-12b-it` / unset | For `api`. Without a key, a remote API counts as not configured |
| `LLM_TIMEOUT_SECONDS` | `60` | Give up on the API after this |
| `LLM_MAX_PENDING` | `2` | Questions running or waiting for the model at once. More get `503` with `Retry-After` |
| `ASSISTANT_MIN_SIMILARITY` | `0.45` | Off-topic cut-off (calibrated on WANDS) |
| `ASSISTANT_CONTEXT_SIZE` | `5` | Products shown to the model |
| `ASSISTANT_RATE_LIMIT_PER_MINUTE` | `10` | Questions per client IP per minute. `0` disables |

Compose builds `DATABASE_URL` from `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (default `retail`). `POSTGRES_PORT`, `REDIS_PORT`, `ELASTICSEARCH_PORT` and `API_PORT` change host ports. Postgres, Redis and Elasticsearch are published on `127.0.0.1` only, so other machines on the network can't reach them.

## Tests

```bash
docker compose up -d db redis elasticsearch
uv run pytest
```

169 tests, mostly against real Postgres, Redis and Elasticsearch with the real embedding model, on the 15-product sample. They use their own database (`retail_test`), index (`products_test`) and Redis DB (15), so they never touch the dev catalog.

| Area | What's covered |
|---|---|
| API | pagination, lookup, 404, out-of-stock items, database changes visible through the API |
| Loader | bad prices, negative stock, empty names, wrong types, unknown columns, duplicate IDs, all errors reported together, idempotent reloads, deletes of missing products, skip only while both stores still hold the catalog, full reload after a failed load, failed search updates repaired without losing the edit |
| Database | `CHECK` constraint rejects a negative price even via direct SQL |
| Caching | miss then hit, TTL, invalidation on write, 404s not cached, Redis down falls back to Postgres |
| Updates | partial `PATCH`, 404, 422 for empty bodies, invalid values, values too large or small for the database columns, null bytes in IDs, read-only fields |
| Auth | no key, wrong key (nothing changes), no key configured (unset or empty) all get 401; reads need no key |
| Rate limiting | IPv4/IPv6 client keys, forged headers ignored, blocks after the limit with `Retry-After`, per-client counts, window reset, expiry, fails open when Redis is down |
| Search | ranking, stemming, filters, `size` vs `total`, updates visible in search, 422 / 503 cases |
| Known gap (kept as a test) | keyword mode finds nothing for "earphones", "parka", "trainers" |
| Semantic and hybrid | synonyms, described needs, nonsense returns nothing, filters inside kNN, hybrid keeps both kinds of win, keyword still works without the model |
| WANDS | conversion, category fallback, deterministic synthetic values, cached files reused, wrong hash rejected, graded labels, NDCG |
| Rank fusion | agreement wins, rank not score, the effect of k, stable ties |
| Assistant (fake model) | reply parsing, prices and discount claims removed, full queue refused with 503, unknown and out-of-stock products dropped, poor text rebuilt, copied example rejected, off-topic refused without calling the model, live database prices, 503 when the model fails, rate limit, never calls a real model |
| Configuration | `DATABASE_URL` required, bad URLs and pool sizes rejected |

**CI** (GitHub Actions, `.github/workflows/`), three workflows that run in parallel:

| Workflow | Jobs | What it checks |
|---|---|---|
| `lint.yml` (Lint) | `ruff` | Ruff lint rules and formatting |
| `tests.yml` (Tests) | `pyright`, `pytest` | Types, and the full suite against Postgres, Redis and Elasticsearch service containers |
| `docker.yml` (Docker) | `compose-smoke-test` | Builds the image, starts the whole Compose stack, checks a cache hit, a keyword search and a semantic search |
| `changes.yml` | `detect` | Reusable: decides whether anything besides docs changed |

On docs-only changes (Markdown, `docs/`, `LICENSE`) every job is skipped, and a skipped job counts as passed, so these checks can be required on `main` without blocking docs PRs. Each workflow runs with read-only permissions, and a newer push cancels the run it replaces.

**Dependabot** opens weekly PRs for Python packages, GitHub Actions and the Docker base image.
