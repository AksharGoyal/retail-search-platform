# Retail Search Platform

[![Tests](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/tests.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/tests.yml) [![Lint](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/lint.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/lint.yml) [![Docker](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/docker.yml/badge.svg)](https://github.com/AksharGoyal/retail-search-platform/actions/workflows/docker.yml)

A product search backend for an online store: a REST API over **43,000 real products**, with keyword, semantic and hybrid search, a **shopping assistant** (RAG with guardrails), caching, auth and rate limiting, and an evaluation on **480 real customer queries**.

**Stack:** Python 3.13 · FastAPI · Postgres · Redis · Elasticsearch · sentence-transformers · transformers (Qwen2.5-0.5B) · Docker Compose · pytest · GitHub Actions

## Results at a glance

| | |
|---|---|
| Search quality, 480 real queries | **Hybrid NDCG@10 0.724** vs keyword 0.698 vs semantic 0.658 |
| Search latency (p50) | keyword 4 ms · hybrid 17 ms |
| Shopping assistant, 24 test questions | **24 of 24**: in-stock picks, no invented discounts, off-topic refused · 0.8 s p50 on a Mac GPU |
| Product lookup latency (p50) | **0.70 ms**, down from 1.42 ms after profiling |
| Tests | 169, against real Postgres, Redis and Elasticsearch, run in CI |

**Data:** [WANDS](https://github.com/wayfair/WANDS), Wayfair's public product search dataset (MIT): real furniture and home products, real queries, human relevance labels. WANDS has no prices or stock, so those are **synthetic** (fixed seed).

## Quick start

Needs Docker with a few GB of memory (Elasticsearch alone uses about 1 GB).

```bash
export ADMIN_API_KEY=$(openssl rand -hex 32)   # optional: lets you change products
docker compose up --build
```

- **First build:** downloads the embedding model and the assistant's model (~1 GB) into the image.
- **First run:** downloads the dataset (~96 MB) and embeds 43k products. Takes several minutes.
- **Later runs:** the catalog is already loaded, so the API is up in under a minute.

Then open **http://localhost:8000/docs** to try every endpoint in the browser, or use the examples below.

## Try it

**Keyword search.** Matches words, ranked by BM25:

```bash
curl 'localhost:8000/search?q=salon+chair&size=3'
```
```json
{"query": "salon chair", "mode": "keyword", "total": 5553, "results": [
  {"score": 39.8, "product": {"id": "W7465", "name": "hair salon chair", "category": "Massage Chairs", "price": 99.0, "stock": 23, ...}},
  {"score": 36.4, "product": {"id": "W25431", "name": "barberpub salon massage chair", ...}},
  {"score": 34.9, "product": {"id": "W9234", "name": "beauty salon task chair", ...}}]}
```

**Semantic search.** Matches meaning, even with no shared words:

```bash
curl 'localhost:8000/search?q=something+comfy+to+read+in&mode=semantic&size=3'
```
```text
newsome linen throw pillow · mybedding mattress pad · mid-century kids chair and ottoman
```

**Hybrid search.** Both rankings merged:

```bash
curl 'localhost:8000/search?q=turquoise+pillows&mode=hybrid&size=3'
```
```text
adaliz fleurs turquoise throw pillow · noriega turquoise geometric pillow · turquoise waters indoor/outdoor pillow
```

**Ask the shopping assistant.** It picks in-stock products; every price comes from the database:

```bash
curl -X POST localhost:8000/assistant -H 'Content-Type: application/json' \
  -d '{"question": "a lamp for reading in bed"}'
```
```json
{"answer": "The best fit is the north reading 31 '' table lamp (Table Lamps, $341.69, in stock).",
 "products": [{"id": "W37641", "price": 341.69, "stock": 145, ...}], "refused": false, ...}
```

Off-topic questions are refused (`"refused": true`), and discount questions get "This store doesn't offer discounts or coupons." In Docker the model runs on CPU, so an answer takes up to a minute; natively on a Mac GPU it takes about a second ([details](docs/assistant.md)).

**Filters:** exact category, in stock only:

```bash
curl 'localhost:8000/search?q=salon+chair&category=Massage+Chairs&in_stock=true&size=2'
```

**Browse products, one page at a time.** `next_after` is the cursor for the next page:

```bash
curl 'localhost:8000/products?limit=3'
```
```json
{"items": [{"id": "W0", "name": "solid wood platform bed", "price": 34.28, ...},
           {"id": "W1", "name": "all-clad 7 qt . slow cooker", ...},
           {"id": "W10", "name": "trestle coffee table", ...}],
 "next_after": "W10"}
```
```bash
curl 'localhost:8000/products?limit=3&after=W10'
```

**Get one product, and watch the cache.** Run it twice: the `X-Cache` header goes `MISS`, then `HIT`.

```bash
curl -i localhost:8000/products/W7465
```

**Change a price.** Needs the admin key:

```bash
curl -X PATCH localhost:8000/products/W7465 \
  -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"price": 89.99}'
```

**Errors you can trigger:**

| Request | Response |
|---|---|
| `curl -i localhost:8000/products/NOPE` | `404` `{"detail": "Product NOPE not found"}` |
| The `PATCH` above without the `X-API-Key` header | `401` `{"detail": "Invalid or missing API key"}` |
| `PATCH` (with the key) and `{"price": -5}` | `422` "Input should be greater than 0" |
| `curl 'localhost:8000/search?q=%20'` | `422` `{"detail": "q must contain non-whitespace text"}` |
| More than 60 searches (or 10 assistant questions) in a minute | `429` with a `Retry-After` header |
| More than 2 assistant questions at once | `503` with a `Retry-After` header |

## How it works

```mermaid
flowchart LR
  subgraph writers [Writes]
    loader[Loader<br/>whole catalog]
    patch[PATCH /products/id<br/>one product]
  end
  subgraph stores [Data]
    pg[(Postgres<br/>source of truth)]
    redis[(Redis<br/>cache, rebuildable)]
    es[(Elasticsearch<br/>text + vectors, rebuildable)]
  end
  subgraph reads [FastAPI reads]
    products[GET /products]
    assistant[POST /assistant]
    search[GET /search]
  end
  llm[Small local LLM]

  loader & patch ==>|1. commit| pg
  loader & patch ==>|2. clear| redis
  loader & patch ==>|3. embed + index| es

  redis -->|cache hit| products
  pg -->|cache miss, lists| products
  pg -->|live price + stock| assistant
  es -->|candidates| assistant
  es -->|ranked results| search
  assistant <-->|picks 1–3| llm
```

Arrows follow the data: thick arrows are writes, numbered in order; thin arrows are reads.

| Request | Path |
|---|---|
| `GET /products/{id}` | Redis cache, else Postgres |
| `GET /products` | Postgres, paginated |
| `PATCH /products/{id}` | API key → Postgres → clear cache → re-index |
| `GET /search` | rate limit → Elasticsearch: keyword, semantic or hybrid |
| `POST /assistant` | rate limit → off-topic check → hybrid search → Postgres → small LLM → checks |

- **Postgres** holds the truth. **Elasticsearch** is a copy for search that can always be rebuilt.
- **The loader** checks every row, then updates Postgres in a single transaction. It skips the whole load if the catalog hasn't changed (2 s instead of minutes).
- **Redis** caches single products and counts searches per client for the rate limit. If Redis is down, both are skipped and the API keeps working.
- **Semantic search** uses a small local model (all-MiniLM-L6-v2): free, offline, no API key.
- **Hybrid** merges the keyword and semantic rankings by position (reciprocal rank fusion).
- **The assistant** retrieves in-stock products, lets a small local model pick 1–3, then checks the answer in code: unknown products dropped, any price or discount claim the model writes removed, poor text rebuilt from database fields.

## Key decisions

| Decision | Why | Cost |
|---|---|---|
| Real dataset + measured eval | 15 hand-written queries said semantic beats keyword; 480 real queries said the opposite | Prices and stock are synthetic |
| Hybrid search | Best on every quality metric | ~4× the latency of keyword |
| Postgres as truth, Elasticsearch as copy | Search can always be rebuilt; no data loss | Search can lag briefly behind updates |
| Cache: delete on write, 5 min TTL | Avoids a race that can leave old prices cached | First read after a change is a miss |
| Rate limit counted in Redis | One shared count across API processes | Fixed window allows bursts at the boundary |
| Writes need an API key, refused if none is set | A missing config can't open writes to everyone | One shared key, no per-user access |
| Keyset pagination | Page 800 as fast as page 1 | Can't jump to page N |
| Assistant facts enforced in code, not the prompt | A 0.5B model picks well but writes poorly and copies examples | Most answers are template text |
| Free local model, not a paid API | No account, no cost, offline | Slow on CPU in Docker (~48 s per answer) |
| Runs locally, not hosted | Free hosting can't fit Elasticsearch or the model | Reviewers run it with one command |

Full reasoning for every choice: **[docs/decisions.md](docs/decisions.md)**.

## Tests

```bash
docker compose up -d db redis elasticsearch
uv run pytest      # 169 tests, ~30 s
uv run pyright     # type check
uv run ruff check && uv run ruff format --check   # lint and formatting
```

Tests use their own database and index, so they never touch the loaded catalog. CI has three workflows, run in parallel on every push and pull request: **Lint** (Ruff), **Tests** (pyright + pytest against real services) and **Docker** (full stack smoke test). Docs-only changes skip the work but still report passing checks. Dependabot opens weekly update PRs.

## More detail

| Doc | What's in it |
|---|---|
| [docs/search.md](docs/search.md) | How each search mode works, both evaluations, where each mode wins and fails |
| [docs/assistant.md](docs/assistant.md) | How the shopping assistant works, its guardrails, results, and how the model was chosen |
| [docs/performance.md](docs/performance.md) | How lookup latency was halved: measurements, cause, fixes |
| [docs/operations.md](docs/operations.md) | Running without Docker, loading data, all settings, what the tests cover |
| [docs/decisions.md](docs/decisions.md) | Every design decision with its trade-off |

## Project layout

```
app/
  main.py          creates the app: startup, shutdown, routers
  routers/         HTTP routes: products, search, assistant
  dependencies.py  shared clients (typed) and FastAPI dependencies
  models.py        product schema and validation
  repository.py    SQL queries
  search.py        Elasticsearch: indexing, keyword, semantic, hybrid
  assistant.py     shopping assistant: prompt and guardrails
  llm.py           model backends: local (transformers) or any OpenAI-compatible API
  embeddings.py    local embedding model
  cache.py         Redis cache
  auth.py          API key check
  ratelimit.py     per-client search limit
  loader.py        load a catalog into Postgres and Elasticsearch
  wands.py         download and convert the WANDS dataset
  config.py, db.py, logs.py   settings, connection pool, logging
scripts/           evaluate.py (search quality), eval_assistant.py, benchmark.py (latency)
sql/schema.sql     tables and constraints
data/products.csv  15-product sample used by tests and CI
tests/             one file per area
docs/              detailed write-ups
```
